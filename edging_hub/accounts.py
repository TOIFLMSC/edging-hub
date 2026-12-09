"""Installation-wide credentials and the boundary between account profiles."""

import hashlib
import hmac
import logging
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

from .handy import StrokeRange
from .presets import Settings
from .store import Store


REGISTRY = "accounts.sqlite3"
OWNER_MARKER = "accounts-initialized"
SETUP_FILE = "admin-setup.code"
BOOTSTRAP_LOCK = ".accounts-bootstrap.lock"
LEGACY_PROFILE_TRACES = (SETUP_FILE, "telegram", "media-cache", "hub.sqlite3-wal", "hub.sqlite3-shm", "hub.sqlite3-journal")
SESSION_SECONDS = 7 * 24 * 60 * 60
SETUP_SECONDS = 24 * 60 * 60
USERNAME = re.compile(r"[a-z0-9][a-z0-9_.-]{2,31}\Z")
log = logging.getLogger("uvicorn.error")

DEVICE_TABLE = """
    CREATE TABLE devices (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id),
        provider TEXT NOT NULL,
        model TEXT,
        label TEXT NOT NULL DEFAULT '' CHECK (length(label) <= 60),
        fingerprint TEXT NOT NULL UNIQUE,
        connection_key TEXT NOT NULL,
        lower INTEGER NOT NULL CHECK (lower BETWEEN 0 AND 99),
        upper INTEGER NOT NULL CHECK (upper BETWEEN 1 AND 100 AND upper>lower),
        max_bpm INTEGER NOT NULL CHECK (max_bpm BETWEEN 1 AND 480),
        selected INTEGER NOT NULL CHECK (selected IN (0,1)),
        stop_pending INTEGER NOT NULL DEFAULT 0 CHECK (stop_pending IN (0,1))
    )
"""
DEVICE_SELECTION = "CREATE UNIQUE INDEX selected_device ON devices(user_id) WHERE selected=1"
DEVICE_COLUMNS = "id,provider,model,label,lower,upper,max_bpm,selected,stop_pending"

SCHEMA = f"""
    CREATE TABLE users (
        id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE,
        owner INTEGER NOT NULL CHECK (owner IN (0,1)),
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1)),
        password TEXT, code TEXT, code_until INTEGER,
        profile_ready INTEGER NOT NULL DEFAULT 0 CHECK (profile_ready IN (0,1)),
        CHECK (password IS NULL OR profile_ready=1)
    );
    CREATE UNIQUE INDEX one_owner ON users(owner) WHERE owner=1;
    CREATE TABLE sessions (
        digest TEXT PRIMARY KEY, user_id TEXT NOT NULL REFERENCES users(id), expires INTEGER NOT NULL
    );
    CREATE INDEX sessions_by_user ON sessions(user_id);
    {DEVICE_TABLE};
    {DEVICE_SELECTION};
    PRAGMA user_version=2;
"""


def private_file(path: Path, value: str):
    with NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w", delete=False) as stream:
        temporary = Path(stream.name)
        stream.write(value)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def unpublished_database(path: Path):
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as stream:
        candidate = Path(stream.name)
    try:
        yield candidate
    finally:
        candidate.unlink(missing_ok=True)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt if salt is not None else secrets.token_bytes(16)
    # OWASP's scrypt configuration for servers without Argon2id.
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=256 * 1024 * 1024)
    return f"{salt.hex()}:{key.hex()}"


def password_matches(password: str, encoded: str | None) -> bool:
    dummy = "0" * 32 + ":" + "0" * 128
    expected = encoded or dummy
    candidate = password_hash(password, bytes.fromhex(expected.split(":", 1)[0]))
    return hmac.compare_digest(candidate, expected) and encoded is not None


def username_key(username: str) -> str:
    return username.strip().lower()


@dataclass(frozen=True)
class Account:
    id: str
    username: str
    owner: bool
    enabled: bool
    activated: bool
    profile_ready: bool

    @staticmethod
    def from_row(row):
        return Account(row["id"], row["username"], bool(row["owner"]), bool(row["enabled"]),
                       row["password"] is not None, bool(row["profile_ready"]))

    def view(self):
        return {"username": self.username, "admin": self.owner, "enabled": self.enabled, "activated": self.activated}


@dataclass(frozen=True)
class Device:
    id: str
    provider: str
    model: str | None
    label: str
    stroke: StrokeRange
    max_bpm: int
    selected: bool
    stop_pending: bool

    @classmethod
    def from_row(cls, row):
        if row is None:
            return None
        return cls(row["id"], row["provider"], row["model"], row["label"],
                   StrokeRange(lower=row["lower"], upper=row["upper"]), row["max_bpm"],
                   bool(row["selected"]), bool(row["stop_pending"]))

    def view(self):
        return dict(id=self.id, provider=self.provider, model=self.model, label=self.label, stroke=self.stroke.model_dump(),
                    max_bpm=self.max_bpm, selected=self.selected)


class Accounts:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.path = self.directory / REGISTRY
        self.setup_file = self.directory / SETUP_FILE
        with self.connect() as db:
            version, = db.execute("PRAGMA user_version").fetchone()
            owners = db.execute("SELECT COUNT(*) FROM users WHERE owner=1 AND enabled=1 AND profile_ready=1")
            if version not in (1, 2) or owners.fetchone()[0] != 1:
                raise ValueError("Реестр учёток Edging Hub повреждён")
            if version == 1:
                self._migrate_devices(db)

    def _migrate_devices(self, db):
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA user_version").fetchone()[0] == 2:
            return
        db.execute(DEVICE_TABLE)
        db.execute(DEVICE_SELECTION)
        rows = db.execute("SELECT u.*,h.fingerprint,h.connection_key FROM handy_owners h JOIN users u ON h.user_id=u.id")
        for row in rows:
            account = Account.from_row(row)
            profile = self.profile_path(account) / "hub.sqlite3"
            Store.verify_profile(profile, recover=True)
            with self.database(profile, "ro") as source:
                data = source.execute("SELECT data FROM settings WHERE id=1").fetchone()
            defaults = Settings.model_validate_json(data[0]) if data else Settings()
            device_id = self._insert_device(db, account.id, row["connection_key"], None, defaults, selected=True)
            # A v1 registry cannot attest the last hardware stop.
            db.execute("UPDATE devices SET stop_pending=1 WHERE id=?", (device_id,))
        db.execute("DROP TABLE handy_owners")
        db.execute("PRAGMA user_version=2")

    @classmethod
    def prepare(cls, directory: Path):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = directory / REGISTRY
        marker = directory / OWNER_MARKER
        if path.exists() and marker.exists():
            return cls(directory)
        with cls.database(directory / BOOTSTRAP_LOCK, "rwc") as bootstrap:
            bootstrap.execute("BEGIN IMMEDIATE")
            if not path.exists():
                interrupted_registry = any(path.with_name(path.name + suffix).exists()
                                           for suffix in ("-wal", "-shm", "-journal"))
                if marker.exists() or (directory / "profiles").exists() or interrupted_registry:
                    raise ValueError("Реестр учёток утрачен. Восстановите резервную копию")
                cls._initialize(directory, path)
            accounts = cls(directory)
            if not marker.exists():
                private_file(marker, "1\n")
            return accounts

    @classmethod
    def _initialize(cls, directory: Path, path: Path):
        legacy = directory / "hub.sqlite3"
        if legacy.exists():
            Store.verify_profile(legacy, recover=True)
        elif any((directory / name).exists() for name in LEGACY_PROFILE_TRACES):
            raise ValueError("База профиля Edging Hub отсутствует. Восстановите резервную копию")
        else:
            with unpublished_database(legacy) as candidate:
                Store(candidate)
                candidate.replace(legacy)
        code = secrets.token_urlsafe(24)
        with unpublished_database(path) as candidate:
            with cls.database(candidate, "rw") as db:
                db.executescript(SCHEMA)
                db.execute("INSERT INTO users (id,username,owner,profile_ready,code,code_until) VALUES (?,?,1,1,?,?)",
                           (uuid4().hex, "admin", digest(code), int(time.time()) + SETUP_SECONDS))
            private_file(directory / SETUP_FILE, code + "\n")
            candidate.replace(path)

    @staticmethod
    @contextmanager
    def database(path, mode):
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def connect(self):
        with self.database(self.path, "rw") as db:
            yield db

    def profile_path(self, account: Account) -> Path:
        if account.owner:
            return self.directory
        if re.fullmatch(r"[0-9a-f]{32}", account.id) is None:
            raise ValueError("Недопустимый идентификатор аккаунта")
        profile = self.directory / "profiles" / account.id
        if profile.resolve() != profile:
            raise ValueError("Каталог аккаунта перенаправлен")
        return profile

    def user(self, username: str) -> Account | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (username_key(username),)).fetchone()
        return Account.from_row(row) if row else None

    def users(self) -> list[Account]:
        with self.connect() as db:
            return [Account.from_row(row) for row in db.execute("SELECT * FROM users ORDER BY owner DESC, username")]

    def owner_pending(self) -> bool:
        with self.connect() as db:
            return db.execute("SELECT password IS NULL FROM users WHERE owner=1").fetchone()[0] == 1

    def add(self, username: str) -> tuple[Account, str]:
        key = username_key(username)
        if USERNAME.fullmatch(key) is None:
            raise ValueError("Логин должен содержать от 3 до 32 латинских букв, цифр или символов . _ -")
        account = Account(uuid4().hex, key, False, True, False, False)
        code = secrets.token_urlsafe(24)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM users WHERE username=?", (key,)).fetchone():
                raise ValueError("Такой логин уже занят")
            db.execute("INSERT INTO users (id,username,owner,code,code_until) VALUES (?,?,0,?,?)",
                       (account.id, key, digest(code), int(time.time()) + SETUP_SECONDS))
        return account, code

    def prepare_new_profile(self, account: Account):
        profile = self.profile_path(account)
        if profile.exists():
            # A previous activation may have prepared the directory before SQLite committed.
            Store.verify_profile(profile / "hub.sqlite3")
            return
        mode = 0o2770 if os.getenv("PULL_CD_REVISION") is not None else 0o700
        try:
            profile.parent.mkdir(mode=mode)
        except FileExistsError:
            if not profile.parent.is_dir():
                raise
        else:
            if os.name == "posix":
                profile.parent.chmod(mode)
        with TemporaryDirectory(dir=self.directory, prefix=".account-profile-") as scratch:
            candidate = Path(scratch) / "profile"
            candidate.mkdir(mode=mode)
            telegram = candidate / "telegram"
            telegram.mkdir(mode=mode)
            if os.name == "posix":
                candidate.chmod(mode)
                telegram.chmod(mode)
            Store(candidate / "hub.sqlite3")
            candidate.replace(profile)

    def login(self, username: str, password: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username=?", (username_key(username),)).fetchone()
        encoded = row["password"] if row and row["enabled"] else None
        if not password_matches(password, encoded):
            return None
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            latest = db.execute("SELECT * FROM users WHERE id=? AND enabled=1", (row["id"],)).fetchone()
            if latest is None or latest["password"] != encoded:
                return None
            return Account.from_row(latest), self.new_session(db, latest["id"])

    def activate(self, username: str, code: str, password: str):
        key, candidate = username_key(username), digest(code)
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username=? AND enabled=1 AND code_until>?",
                             (key, int(time.time()))).fetchone()
        if row is None or not row["code"] or not hmac.compare_digest(row["code"], candidate):
            return None
        encoded = password_hash(password)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM users WHERE id=? AND code=? AND code_until>? AND enabled=1",
                                 (row["id"], candidate, int(time.time()))).fetchone()
            if current is None:
                return None
            if not current["profile_ready"]:
                self.prepare_new_profile(Account.from_row(current))
            updated = db.execute("UPDATE users SET password=?,code=NULL,code_until=NULL,profile_ready=1 "
                                 "WHERE id=? RETURNING *", (encoded, row["id"])).fetchone()
            db.execute("DELETE FROM sessions WHERE user_id=?", (row["id"],))
            token = self.new_session(db, row["id"])
        if row["owner"]:
            self.remove_consumed_setup_code(row["id"])
        return Account.from_row(updated), token

    def remove_consumed_setup_code(self, user_id):
        try:
            with self.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                code, = db.execute("SELECT code FROM users WHERE id=?", (user_id,)).fetchone()
                if code is None:
                    self.setup_file.unlink(missing_ok=True)
        except (OSError, sqlite3.Error):
            log.warning("Не удалось удалить файл использованного кода Edging Hub")

    def reset(self, username: str, *, offline=False) -> str:
        account = self.user(username)
        if account is None or not account.enabled or (account.owner and not offline):
            raise ValueError("Нельзя сбросить доступ к этой учётной записи")
        code = secrets.token_urlsafe(24)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if account.owner:
                private_file(self.setup_file, code + "\n")
            db.execute("UPDATE users SET password=NULL,code=?,code_until=? WHERE id=?",
                       (digest(code), int(time.time()) + SETUP_SECONDS, account.id))
            db.execute("DELETE FROM sessions WHERE user_id=?", (account.id,))
        return code

    def change_password(self, account: Account, source_token: str, current: str, password: str):
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE id=? AND enabled=1", (account.id,)).fetchone()
        if row is None or not password_matches(current, row["password"]):
            return None
        encoded = password_hash(password)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            session = db.execute("SELECT 1 FROM sessions WHERE digest=? AND user_id=? AND expires>?",
                                 (digest(source_token), account.id, int(time.time()))).fetchone()
            if session is None:
                return None
            updated = db.execute("UPDATE users SET password=? WHERE id=? AND enabled=1 AND password=? RETURNING *",
                                 (encoded, account.id, row["password"])).fetchone()
            if updated is None:
                return None
            db.execute("DELETE FROM sessions WHERE user_id=?", (account.id,))
            return Account.from_row(updated), self.new_session(db, account.id)

    def set_enabled(self, username: str, enabled: bool):
        account = self.user(username)
        if account is None or account.owner:
            raise ValueError("Нельзя изменить доступ к этой учётной записи")
        with self.connect() as db:
            db.execute("UPDATE users SET enabled=? WHERE id=?", (enabled, account.id))
            if not enabled:
                db.execute("DELETE FROM sessions WHERE user_id=?", (account.id,))

    @staticmethod
    def new_session(db, account_id: str):
        token = secrets.token_urlsafe(32)
        now = int(time.time())
        db.execute("DELETE FROM sessions WHERE expires<=?", (now,))
        db.execute("INSERT INTO sessions VALUES (?,?,?)", (digest(token), account_id, now + SESSION_SECONDS))
        return token

    def session(self, token: str | None) -> Account | None:
        if not token or len(token) != 43:
            return None
        with self.connect() as db:
            row = db.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id "
                             "WHERE s.digest=? AND s.expires>? AND u.enabled=1 AND u.password IS NOT NULL",
                             (digest(token), int(time.time()))).fetchone()
        return Account.from_row(row) if row else None

    def logout(self, token: str | None):
        if token and len(token) == 43:
            with self.connect() as db:
                db.execute("DELETE FROM sessions WHERE digest=?", (digest(token),))

    def handy_key(self, account_id):
        with self.connect() as db:
            row = db.execute("SELECT connection_key FROM devices WHERE user_id=? AND provider='handy' AND selected=1",
                             (account_id,)).fetchone()
        return row["connection_key"] if row else None

    def handy_owner(self, connection_key):
        with self.connect() as db:
            row = db.execute("SELECT user_id FROM devices WHERE fingerprint=?", (digest(connection_key),)).fetchone()
        return row["user_id"] if row else None

    @staticmethod
    def _insert_device(db, account_id, connection_key, model, settings, *, selected):
        device_id = uuid4().hex
        db.execute("INSERT INTO devices (id,user_id,provider,model,fingerprint,connection_key,"
                   "lower,upper,max_bpm,selected) VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (device_id, account_id, "handy", model, digest(connection_key), connection_key,
                    settings.handy_stroke.lower, settings.handy_stroke.upper, settings.max_bpm, selected))
        return device_id

    def devices(self, account_id):
        with self.connect() as db:
            rows = db.execute(f"SELECT {DEVICE_COLUMNS} FROM devices WHERE user_id=? ORDER BY rowid", (account_id,))
            return [Device.from_row(row) for row in rows]

    def device(self, account_id, device_id):
        with self.connect() as db:
            return self._device(db, account_id, device_id)

    @staticmethod
    def _device(db, account_id, device_id):
        return Device.from_row(db.execute(f"SELECT {DEVICE_COLUMNS} FROM devices WHERE id=? AND user_id=?",
                                          (device_id, account_id)).fetchone())

    def device_key(self, account_id, device_id):
        with self.connect() as db:
            row = db.execute("SELECT connection_key FROM devices WHERE id=? AND user_id=? AND provider='handy'",
                             (device_id, account_id)).fetchone()
        return row[0] if row else None

    def add_device(self, account_id, connection_key, model, *, settings=None, select=False):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,user_id FROM devices WHERE fingerprint=?", (digest(connection_key),)).fetchone()
            if row and row["user_id"] != account_id:
                raise sqlite3.IntegrityError("Device already owned")
            device_id = row["id"] if row else self._insert_device(
                db, account_id, connection_key, model, settings or Settings(), selected=False)
            if row and model is not None:
                db.execute("UPDATE devices SET model=? WHERE id=?", (model, device_id))
            if select:
                self._select_device(db, account_id, device_id)
            return self._device(db, account_id, device_id)

    @staticmethod
    def _select_device(db, account_id, device_id):
        db.execute("UPDATE devices SET selected=0 WHERE user_id=? AND selected=1", (account_id,))
        db.execute("UPDATE devices SET selected=1 WHERE id=? AND user_id=?", (device_id, account_id))

    def select_device(self, account_id, device_id):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if self._device(db, account_id, device_id) is None:
                return None
            self._select_device(db, account_id, device_id)
            return self._device(db, account_id, device_id)

    def unselect_device(self, account_id, device_id):
        with self.connect() as db:
            db.execute("UPDATE devices SET selected=0 WHERE id=? AND user_id=?", (device_id, account_id))

    def update_device(self, account_id, device_id, *, stroke=None, max_bpm=None, label=None):
        with self.connect() as db:
            db.execute("UPDATE devices SET lower=coalesce(?,lower),upper=coalesce(?,upper),"
                       "max_bpm=coalesce(?,max_bpm),label=coalesce(?,label) WHERE id=? AND user_id=?",
                       (stroke.lower if stroke else None, stroke.upper if stroke else None,
                        max_bpm, label, device_id, account_id))
            return self._device(db, account_id, device_id)

    def remove_device(self, account_id, device_id):
        with self.connect() as db:
            return db.execute("DELETE FROM devices WHERE id=? AND user_id=? AND stop_pending=0",
                              (device_id, account_id)).rowcount == 1

    def device_motion(self, account_id, device_id, pending):
        with self.connect() as db:
            updated = db.execute("UPDATE devices SET stop_pending=? WHERE id=? AND user_id=? AND selected=1",
                                 (pending, device_id, account_id))
            if updated.rowcount != 1:
                raise sqlite3.IntegrityError("Device changed before motion")
