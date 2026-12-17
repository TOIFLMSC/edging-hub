"""Pull CD adapter and offline profile snapshot for Edging Hub."""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import NamedTuple
from urllib.parse import urlsplit
from urllib.request import urlopen


DATABASE = Path('hub.sqlite3')
CIVET_DATABASE = Path('hub.civet.sqlite3')
SESSION = Path('telegram/user.session')
TELEGRAM_CONFIG = Path('telegram/application.json')
EMPTY = Path('empty-profile')
REGISTRY = Path('accounts.sqlite3')
ACCOUNTS_MARKER = Path('accounts-initialized')
ADMIN_SETUP = Path('admin-setup.code')
PROFILES = Path('profiles')
HANDY_CREDENTIAL = Path('/etc/pull-cd/edging-hub/handy-credential.json')
PROFILE_FILES = (DATABASE, CIVET_DATABASE, TELEGRAM_CONFIG, SESSION)
PROFILE_DATABASES = (DATABASE, CIVET_DATABASE, SESSION)
PROFILE_ID = re.compile(r'[0-9a-f]{32}')
SIDECARS = ('-wal', '-shm', '-journal')
PROFILE_TABLES = {2: ('presets', 'settings', 'games', 'game_events', 'game_commands'),
                  3: ('shown_media', 'pending_reads'), 5: ('media_plans',), 6: ('shown_origins',)}


class RegistryState(NamedTuple):
    registered: set[str]
    required: set[str]
    owner_code: str | None
    owner_id: str | None
    version: int
    pending_stops: set[tuple[str, str]]


def readonly(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def verify_database(path, tables=None, *, integrity=True):
    with closing(readonly(path)) as db:
        if integrity and db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity check failed')
        if tables is None:
            version, = db.execute('PRAGMA user_version').fetchone()
            if not 2 <= version <= max(PROFILE_TABLES):
                raise ValueError('Unsupported Edging Hub database version')
            tables = {table for since, names in PROFILE_TABLES.items() if since <= version for table in names}
        available = {name for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
        if not set(tables).issubset(available):
            raise ValueError('SQLite is missing required tables')


def database_copy(source, destination):
    with closing(readonly(source)) as original, closing(sqlite3.connect(destination)) as target:
        original.backup(target)


def checked_path(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    right_type = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not right_type or path.is_junction():
        raise ValueError(f'Unsafe Edging Hub data path: {path.name}')
    return True


def sidecars(path):
    return [path.with_name(path.name + suffix) for suffix in SIDECARS]


def checked_database(path):
    remaining = [checked_path(auxiliary) for auxiliary in sidecars(path)]
    exists = checked_path(path)
    if not exists and any(remaining):
        raise ValueError(f'Edging Hub database is missing: {path.name}')
    return exists


def profile_entries(folder):
    parent = folder / PROFILES
    if not checked_path(parent, directory=True):
        return set()
    entries = set()
    for profile in parent.iterdir():
        if PROFILE_ID.fullmatch(profile.name) is None:
            raise ValueError('Invalid Edging Hub profile path')
        checked_path(profile, directory=True)
        entries.add(profile.name)
    return entries


def registry_profiles(folder, *, integrity, require_marker=True):
    has_registry = checked_database(folder / REGISTRY)
    has_marker = checked_path(folder / ACCOUNTS_MARKER)
    checked_path(folder / ADMIN_SETUP)
    if has_marker != has_registry and (require_marker or not has_registry):
        raise ValueError('Edging Hub accounts registry or initialization marker is missing')
    if not has_registry:
        return RegistryState(set(), set(), None, None, 0, set())
    with closing(readonly(folder / REGISTRY)) as db:
        version, = db.execute('PRAGMA user_version').fetchone()
        if version not in (1, 2):
            raise ValueError('Unsupported Edging Hub accounts database version')
        device_table = 'handy_owners' if version == 1 else 'devices'
        verify_database(folder / REGISTRY, ('users', 'sessions', device_table), integrity=integrity)
        if integrity and db.execute('PRAGMA foreign_key_check').fetchone() is not None:
            raise ValueError('Edging Hub accounts database has invalid references')
        rows = db.execute('SELECT id, owner, enabled, code, profile_ready, password IS NOT NULL FROM users').fetchall()
        db.execute('SELECT username, code_until FROM users LIMIT 0')
        db.execute('SELECT digest, user_id, expires FROM sessions LIMIT 0')
        if version == 1:
            db.execute('SELECT fingerprint, user_id, connection_key FROM handy_owners LIMIT 0')
            pending = set(db.execute('SELECT user_id,fingerprint FROM handy_owners'))
        else:
            db.execute('SELECT id, provider, model, label, fingerprint, user_id, connection_key, '
                       'lower, upper, max_bpm, selected, stop_pending FROM devices LIMIT 0')
            if db.execute('SELECT 1 FROM devices WHERE selected=1 GROUP BY user_id HAVING count(*)>1').fetchone():
                raise ValueError('Edging Hub device catalog has multiple selected devices for one user')
            pending = set(db.execute('SELECT user_id,fingerprint FROM devices WHERE stop_pending=1'))
    if any(not isinstance(user_id, str) or PROFILE_ID.fullmatch(user_id) is None
           for user_id, *_ in rows):
        raise ValueError('Invalid Edging Hub account profile identifier')
    if any(owner not in (0, 1) or enabled not in (0, 1) or ready not in (0, 1) or active and not ready
           for _, owner, enabled, _, ready, active in rows):
        raise ValueError('Invalid Edging Hub account state')
    owners = [(enabled, ready, code, user_id) for user_id, owner, enabled, code, ready, _ in rows if owner == 1]
    if len(owners) != 1 or owners[0][:2] != (1, 1):
        raise ValueError('Edging Hub accounts database requires one enabled owner')
    registered = {user_id for user_id, owner, *_ in rows if not owner}
    required = {user_id for user_id, owner, _, _, ready, _ in rows if not owner and ready}
    return RegistryState(registered, required, owners[0][2], owners[0][3], version, pending)


def profile_files(folder):
    checked_path(folder / 'telegram', directory=True)
    return {relative for relative in PROFILE_FILES
            if (checked_path if relative == TELEGRAM_CONFIG else checked_database)(folder / relative)}


def has_profile_traces(folder):
    return (bool(profile_files(folder))
            or checked_path(folder / ADMIN_SETUP)
            or checked_path(folder / 'telegram/dialog-catalog.json')
            or checked_path(folder / 'media-cache', directory=True)
            or checked_path(folder / PROFILES, directory=True))


def verify_profile(folder, *, integrity):
    available = profile_files(folder)
    if DATABASE not in available:
        raise ValueError('Edging Hub database is missing')
    verify_database(folder / DATABASE, integrity=integrity)
    if CIVET_DATABASE in available:
        verify_database(folder / CIVET_DATABASE, ('recording', 'event'), integrity=integrity)
    if TELEGRAM_CONFIG in available:
        config = json.loads((folder / TELEGRAM_CONFIG).read_bytes())
        if (not isinstance(config, dict) or type(config.get('api_id')) is not int
                or not config['api_id'] or not config.get('api_hash')):
            raise ValueError('Invalid Telegram application configuration')
    if SESSION in available:
        if TELEGRAM_CONFIG not in available:
            raise ValueError('Telegram application configuration is missing')
        verify_database(folder / SESSION, ('sessions',), integrity=integrity)


def verify(folder, *, integrity=True, bootstrap=False):
    checked_path(folder, directory=True)
    registry = registry_profiles(folder, integrity=integrity)
    existing = profile_entries(folder)
    if existing - registry.registered:
        raise ValueError('Edging Hub data contains an unregistered account profile')
    if registry.required - existing:
        raise ValueError('Edging Hub account profile directory is missing')
    empty = checked_path(folder / EMPTY)
    if not checked_database(folder / DATABASE):
        if ((empty or bootstrap) and not checked_path(folder / REGISTRY)
                and not has_profile_traces(folder)):
            return (), None
        raise ValueError('Edging Hub database is missing')
    if empty:
        raise ValueError('Edging Hub snapshot contains both data and an empty marker')
    profiles = (Path(), *(PROFILES / item for item in sorted(existing)))
    for profile in profiles:
        verify_profile(folder / profile, integrity=integrity)
    return profiles, registry.owner_code


def recover_hot_journal(path):
    journal = path.with_name(path.name + '-journal')
    if checked_database(path) and checked_path(journal):
        # SQLite may need to roll back an interrupted write before any read-only checks.
        with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True)) as db:
            db.execute('SELECT name FROM sqlite_schema LIMIT 1').fetchone()


def recover_live_profile(folder):
    checked_path(folder, directory=True)
    if checked_path(folder / ACCOUNTS_MARKER):
        recover_hot_journal(folder / REGISTRY)
    registered = registry_profiles(folder, integrity=False).registered
    existing = profile_entries(folder)
    if existing - registered:
        raise ValueError('Edging Hub data contains an unregistered account profile')
    profiles = (folder, *(folder / PROFILES / profile for profile in sorted(existing)))
    for profile in profiles:
        files = profile_files(profile)
        for relative in PROFILE_DATABASES:
            if relative in files:
                recover_hot_journal(profile / relative)


@contextmanager
def offline_snapshot_source(data, destination, recover):
    if not recover:
        yield data
        return
    checked_path(data, directory=True)
    profiles = (Path(), *(PROFILES / profile for profile in sorted(profile_entries(data))))
    databases = (REGISTRY, *(profile / name for profile in profiles for name in PROFILE_DATABASES))
    if not any(checked_path(data / path.with_name(path.name + '-journal')) for path in databases):
        yield data
        return
    if not checked_database(data / DATABASE) and has_profile_traces(data):
        raise ValueError('Edging Hub database is missing')
    # The backup UID may only be able to read files owned by the app. SQLite
    # recovery runs on private copies from the stopped service in that case too.
    with TemporaryDirectory(prefix='.sqlite-recovery-', dir=destination.parent) as temporary:
        scratch = Path(temporary)
        files = {name for name in (ACCOUNTS_MARKER, EMPTY) if checked_path(data / name)}
        if checked_database(data / REGISTRY):
            files.add(REGISTRY)
        for profile in profiles:
            (scratch / profile).mkdir(mode=0o700, parents=True, exist_ok=True)
            files.update(profile / name for name in profile_files(data / profile))
        files.update(auxiliary for path in databases if path in files
                     for auxiliary in sidecars(path) if checked_path(data / auxiliary))
        for path in files:
            target = scratch / path
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(data / path, target)
        recover_live_profile(scratch)
        yield scratch


def make_directory(path, *, shared):
    if not checked_path(path, directory=True):
        path.mkdir(mode=0o770 if shared else 0o700)
        if shared:
            path.chmod(0o2770)


def copy_data(source, target, *, database, mode):
    if database:
        database_copy(source, target)
    else:
        shutil.copyfile(source, target)
    target.chmod(mode)


def snapshot(data, destination, *, bootstrap=False, recover=False):
    if not checked_path(destination, directory=True) or any(destination.iterdir()):
        raise ValueError('Edging Hub snapshot needs an empty destination directory')
    with offline_snapshot_source(data, destination, recover) as source:
        write_snapshot(source, destination, bootstrap)


def write_snapshot(data, destination, bootstrap):
    profiles, _ = verify(data, integrity=False, bootstrap=bootstrap)
    for profile in profiles:
        if profile.parts:
            make_directory(destination / PROFILES, shared=False)
            make_directory(destination / profile, shared=False)
        for relative in profile_files(data / profile):
            target = destination / profile / relative
            make_directory(target.parent, shared=False)
            copy_data(data / profile / relative, target, database=relative != TELEGRAM_CONFIG, mode=0o600)
    if checked_path(data / REGISTRY):
        copy_data(data / REGISTRY, destination / REGISTRY, database=True, mode=0o600)
        copy_data(data / ACCOUNTS_MARKER, destination / ACCOUNTS_MARKER, database=False, mode=0o600)
    if not profiles:
        (destination / EMPTY).touch(mode=0o600)
    verify(destination)


def require_profile(folder):
    checked_path(folder, directory=True)
    if not checked_database(folder / DATABASE):
        raise ValueError('Edging Hub database is missing')


def ready_profile(folder, *, recover=False):
    try:
        if recover:
            recover_live_profile(folder)
        require_profile(folder)
        verify(folder, integrity=False)
    except (OSError, sqlite3.Error, ValueError):
        print('Рабочая база Edging Hub недоступна или не прошла проверку схемы', file=sys.stderr)
        return False
    return True


def export_profile(data, destination):
    require_profile(data)
    destination.mkdir(mode=0o700)
    snapshot(data, destination, recover=True)


def replace_data(source, target, *, database=False, mode=0o660):
    temporary = None
    try:
        if checked_path(source):
            with NamedTemporaryFile(dir=target.parent, delete=False) as stream:
                temporary = Path(stream.name)
            copy_data(source, temporary, database=database, mode=mode)
        if database:
            for auxiliary in sidecars(target):
                auxiliary.unlink(missing_ok=True)
        if temporary is None:
            target.unlink(missing_ok=True)
        else:
            temporary.replace(target)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def setup_matches(path, digest):
    if digest is None or not checked_path(path):
        return False
    with path.open('rb') as stream:
        return sha256(stream.read(257).strip()).hexdigest() == digest


def read_restore_target_registry(data):
    if not checked_path(data / REGISTRY.with_name(REGISTRY.name + '-journal')):
        return registry_profiles(data, integrity=False, require_marker=False)
    # Applying a snapshot can still see the same interrupted transaction that
    # was rolled back only on the private copy used to create that snapshot.
    with TemporaryDirectory(prefix='edging-hub-restore-registry-') as temporary:
        scratch = Path(temporary)
        for relative in (REGISTRY, ACCOUNTS_MARKER, *sidecars(REGISTRY)):
            if checked_path(data / relative):
                shutil.copyfile(data / relative, scratch / relative)
        recover_hot_journal(scratch / REGISTRY)
        return registry_profiles(scratch, integrity=False, require_marker=False)


def apply(source, data):
    profiles, owner_code = verify(source)
    if checked_path(data, directory=True) and source.samefile(data):
        raise ValueError('Edging Hub restore requires a separate source directory')
    proposed = registry_profiles(source, integrity=False)
    current = set()
    if checked_database(data / REGISTRY):
        target = read_restore_target_registry(data)
        current = target.registered
        if proposed.owner_id is not None and target.owner_id != proposed.owner_id:
            raise ValueError('The snapshot belongs to another Edging Hub owner. Restore to a new data directory')
        pending_would_disappear = target.pending_stops - proposed.pending_stops
        safety_downgrade = target.version == 2 and proposed.version < 2 and bool(target.pending_stops)
        if pending_would_disappear or safety_downgrade:
            raise ValueError('Handy stop is unconfirmed. Confirm it before restoring over this directory')
    elif proposed.owner_id is not None and checked_path(data / ACCOUNTS_MARKER):
        raise ValueError('Existing Edging Hub owner cannot be verified. Restore to a new data directory')
    if current - proposed.registered or profile_entries(data) - {profile.name for profile in profiles}:
        raise ValueError('Existing accounts would be lost. Restore to a new Edging Hub data directory')
    checked_database(data / REGISTRY)
    checked_path(data / ACCOUNTS_MARKER)
    checked_path(data / ADMIN_SETUP)
    new_setup = checked_path(source / ADMIN_SETUP)
    if new_setup and not setup_matches(source / ADMIN_SETUP, owner_code):
        raise ValueError('Admin setup code does not match the Edging Hub accounts database')
    keep_setup = not new_setup and setup_matches(data / ADMIN_SETUP, owner_code)
    for profile in profiles or (Path(),):
        profile_files(data / profile)
        checked_path(data / profile / 'telegram/dialog-catalog.json')

    data.parent.mkdir(mode=0o770, parents=True, exist_ok=True)
    make_directory(data, shared=True)
    for profile in profiles or (Path(),):
        if profile.parts:
            make_directory(data / PROFILES, shared=True)
            make_directory(data / profile, shared=True)
        telegram = data / profile / 'telegram'
        make_directory(telegram, shared=True)
        for relative in PROFILE_FILES:
            replace_data(source / profile / relative, data / profile / relative,
                         database=relative != TELEGRAM_CONFIG)
        (telegram / 'dialog-catalog.json').unlink(missing_ok=True)
    replace_data(source / REGISTRY, data / REGISTRY, database=True)
    replace_data(source / ACCOUNTS_MARKER, data / ACCOUNTS_MARKER)
    if not keep_setup:
        replace_data(source / ADMIN_SETUP, data / ADMIN_SETUP, mode=0o600)


def release_python(release):
    return release / 'runtime/bin/python'


def stage(release):
    wheels = release / 'install-inputs'
    package, = wheels.glob('edging_hub-*.whl')
    subprocess.run([sys.executable,'-m','venv','--copies',str(release / 'runtime')], check=True)
    python = release_python(release)
    subprocess.run([python,'-m','pip','install','--no-index','--find-links',wheels,package], check=True)
    subprocess.run([python,'-m','pip','check'], check=True)
    subprocess.run([python,'-c','from edging_hub.__main__ import main'], cwd=release, check=True)


def migrate(release, candidate):
    profiles, _ = verify(candidate, integrity=False)
    release, candidate = release.resolve(), candidate.resolve()
    subprocess.run(
        [release_python(release), '-c', '''
from importlib.util import find_spec
import json
from pathlib import Path
from sys import argv, stdin

from edging_hub.store import Store

root = Path(argv[1])
accounts_supported = find_spec('edging_hub.accounts') is not None
if not accounts_supported and (root / 'accounts.sqlite3').exists():
    raise ValueError('Edging Hub release predates accounts and cannot open this snapshot')
Store(root / 'hub.sqlite3', create=(root / 'empty-profile').is_file())
for relative in json.load(stdin):
    Store(root / relative / 'hub.sqlite3', create=False)
if accounts_supported:
    from edging_hub.accounts import Accounts

    Accounts.prepare(root)
''', candidate],
        cwd=release,
        check=True,
        input=json.dumps([profile.as_posix() for profile in profiles if profile.parts]),
        text=True,
    )
    (candidate / EMPTY).unlink(missing_ok=True)


def import_profile(release, source, data):
    require_profile(source)
    verify(source)
    checked_path(data, directory=True)
    if (not checked_path(source / REGISTRY)
            and (checked_path(data / REGISTRY) or checked_path(data / ACCOUNTS_MARKER))):
        raise ValueError('Cannot import a legacy snapshot over existing Edging Hub accounts')
    with TemporaryDirectory(prefix='edging-hub-import-') as temp:
        candidate = Path(temp)
        snapshot(source, candidate)
        require_profile(candidate)
        migrate(release, candidate)
        apply(candidate, data)


def health_url():
    url = urlsplit(os.environ['PULL_CD_HEALTH_URL'])
    if url.scheme != 'http' or url.hostname != '127.0.0.1' or not url.port:
        raise ValueError('Edging Hub needs a dedicated loopback address')
    return url


def read_status(path):
    with urlopen(health_url()._replace(path=path).geturl(), timeout=2) as response:
        return json.loads(response.read(4097))


def can_stop(data):
    if not ready_profile(data):
        return False
    try:
        health = read_status('/api/health')
        if not isinstance(health, dict) or health.get('service') != 'edging_hub' or health.get('status') != 'ok':
            return False
        if 'active_game' in health:
            return health['active_game'] is False
        return read_status('/api/live') == {'id': None, 'preset': None}
    except (OSError, ValueError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest='operation', required=True)
    for name, args in {'stage': ('release',), 'start': ('release',), 'migrate': ('release', 'path'),
                       'verify': ('path',), 'snapshot': ('path',), 'apply': ('path',),
                       'export': ('profile', 'path'), 'import': ('release', 'path'), 'can-stop': ()}.items():
        command = subcommands.add_parser(name)
        for arg in args:
            command.add_argument(arg, type=Path)
    args = parser.parse_args()
    if args.operation == 'verify':
        verify(args.path)
    elif args.operation == 'stage':
        stage(args.release)
    elif args.operation == 'migrate':
        migrate(args.release, args.path)
    elif args.operation == 'can-stop':
        return 0 if can_stop(Path(os.environ['PULL_CD_DATA'])) else 75
    elif args.operation == 'export':
        export_profile(args.profile, args.path)
    else:
        data = Path(os.environ['PULL_CD_DATA'])
        if args.operation == 'snapshot':
            snapshot(data, args.path, bootstrap=os.environ.get('PULL_CD_BOOTSTRAP') == '1', recover=True)
        elif args.operation == 'apply':
            apply(args.path, data)
        elif args.operation == 'import':
            import_profile(args.release, args.path, data)
        elif args.operation == 'start':
            if not ready_profile(data, recover=True):
                return 75
            executable = release_python(args.release)
            arguments = [str(executable), '-m', 'edging_hub', '--no-browser',
                         '--data-dir', str(data), '--port', str(health_url().port)]
            if checked_path(data / REGISTRY) and checked_path(HANDY_CREDENTIAL):
                arguments.extend(['--handy-credential-file', str(HANDY_CREDENTIAL)])
            os.execv(executable, arguments)
    return 0


if __name__ == '__main__':
    sys.exit(main())
