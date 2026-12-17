import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
import sys

from fastapi.testclient import TestClient
import pytest

from edging_hub.account_app import create_account_app
from edging_hub.accounts import Accounts, digest
from edging_hub.app import create_app
from edging_hub.store import Store


def provision_profile(accounts, username):
    user, code = accounts.add(username)
    assert accounts.activate(username, code, 'fixture account password') is not None
    return user


def adapter_module():
    path = Path(__file__).resolve().parents[1] / 'deploy' / 'adapter.py'
    spec = importlib.util.spec_from_file_location('deploy_adapter', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def set_legacy_database(store):
    with closing(store.connect()) as db, db:
        db.execute('DROP TABLE shown_origins')
        db.execute('DROP TABLE media_plans')
        db.execute('DROP TABLE pending_reads')
        db.execute('CREATE TABLE pending_reads(account TEXT, peer TEXT, message INTEGER)')
        db.execute("INSERT INTO pending_reads VALUES ('1', '2', 3)")
        db.execute('PRAGMA user_version=3')


def test_snapshot_restores_profile_and_omits_cache(tmp_path):
    adapter = adapter_module()
    source, snapshot, target = [tmp_path / folder for folder in ('source', 'snapshot', 'target')]
    store = Store(source / 'hub.sqlite3')
    with closing(store.connect()) as db, db:
        db.execute("INSERT INTO presets VALUES ('preset', 1, '{}')")
        db.execute("INSERT INTO games VALUES ('run', '{}', '{}', 'completed')")
        db.execute("INSERT INTO game_events VALUES ('run', 1, '{}')")
        db.execute("INSERT INTO shown_media VALUES ('1','2',3,NULL)")
        db.execute("INSERT INTO pending_reads VALUES ('1','2',0,3)")
    with closing(sqlite3.connect(source / 'hub.civet.sqlite3')) as db, db:
        db.execute('CREATE TABLE recording (id TEXT)')
        db.execute('CREATE TABLE event (id TEXT)')
        db.execute("INSERT INTO event VALUES ('fixture-event')")
    tg = source / 'telegram'
    tg.mkdir()
    (tg / 'application.json').write_text(json.dumps(dict(api_id=1, api_hash='fixture')))
    with closing(sqlite3.connect(tg / 'user.session')) as db, db:
        db.execute('CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, auth_key BLOB)')
        db.execute('INSERT INTO sessions VALUES (2, X\'AB\')')
    (tg / 'dialog-catalog.json').write_text('{}')
    (source / 'media-cache').mkdir()
    snapshot.mkdir()
    adapter.snapshot(source, snapshot)
    adapter.verify(snapshot)
    assert not (snapshot / 'media-cache').exists()
    assert not (snapshot / 'telegram/dialog-catalog.json').exists()
    adapter.apply(snapshot, target)
    with closing(sqlite3.connect(target / 'hub.sqlite3')) as db:
        for table in ('presets', 'games', 'game_events', 'shown_media', 'pending_reads'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone() == (1,)
    with closing(sqlite3.connect(target / 'hub.civet.sqlite3')) as db:
        assert db.execute('SELECT id FROM event').fetchone() == ('fixture-event',)
    with closing(sqlite3.connect(target / 'telegram/user.session')) as db:
        assert db.execute('SELECT auth_key FROM sessions').fetchone() == (b'\xab',)

    empty = tmp_path / 'empty'
    empty.mkdir()
    with pytest.raises(ValueError, match='Edging Hub database is missing'):
        adapter.snapshot(tmp_path / 'fresh', empty)
    assert not list(empty.iterdir())
    adapter.snapshot(tmp_path / 'fresh', empty, bootstrap=True)
    adapter.verify(empty)
    adapter.apply(empty, target)
    assert not (target / 'telegram/user.session').exists()
    assert not (target / 'telegram/application.json').exists()
    assert not (target / 'hub.sqlite3').exists()
    assert not (target / 'hub.civet.sqlite3').exists()


def test_snapshot_rejects_corrupt_database(tmp_path):
    adapter = adapter_module()
    (tmp_path / 'hub.sqlite3').write_text('invalid sqlite')
    with pytest.raises(sqlite3.DatabaseError):
        adapter.verify(tmp_path)


@pytest.mark.parametrize('trace', ('hub.sqlite3-wal', 'telegram/user.session-wal',
                                   'telegram/dialog-catalog.json', 'media-cache', 'profiles', 'admin-setup.code'))
def test_bootstrap_refuses_to_replace_a_profile_with_missing_database(tmp_path, trace):
    adapter = adapter_module()
    source, snapshot = tmp_path / 'source', tmp_path / 'snapshot'
    original = source / trace
    original.parent.mkdir(parents=True)
    if trace in {'media-cache', 'profiles'}:
        original.mkdir()
    else:
        original.write_bytes(b'existing state')
    snapshot.mkdir()
    with pytest.raises(ValueError, match='Edging Hub database is missing'):
        adapter.snapshot(source, snapshot, bootstrap=True)
    assert original.exists()
    assert not list(snapshot.iterdir())


def test_bootstrap_allows_an_empty_telegram_directory_left_by_rollback(tmp_path):
    adapter = adapter_module()
    source, snapshot = tmp_path / 'source', tmp_path / 'snapshot'
    (source / 'telegram').mkdir(parents=True)
    snapshot.mkdir()
    adapter.snapshot(source, snapshot, bootstrap=True)
    assert (snapshot / 'empty-profile').is_file()
    adapter.verify(snapshot)


def test_snapshot_rejects_a_registry_sidecar_without_the_registry(tmp_path):
    adapter = adapter_module()
    Store(tmp_path / 'hub.sqlite3')
    (tmp_path / 'accounts.sqlite3-wal').touch()
    with pytest.raises(ValueError, match='Edging Hub database is missing: accounts.sqlite3'):
        adapter.verify(tmp_path, bootstrap=True)


@pytest.mark.parametrize('operation', ('start', 'snapshot', 'local-profile'))
def test_recovers_a_hot_journal_only_in_the_working_profile(tmp_path, operation):
    adapter = adapter_module()
    if operation == 'local-profile':
        database = tmp_path / 'hub.sqlite3'
        Store(database)
        statement = 'INSERT INTO presets VALUES (?, 1, ?)'
        rows = [(str(i), 'payload' * 60) for i in range(1024)]
        table = 'presets'
    else:
        accounts = Accounts.prepare(tmp_path)
        database = accounts.path
        owner = accounts.user('admin')
        statement = 'INSERT INTO sessions VALUES (?, ?, 9999999999)'
        rows = [(f'{i}: ' + 'payload' * 60, owner.id) for i in range(1024)]
        table = 'sessions'
    with closing(sqlite3.connect(database)) as db, db:
        db.executemany(statement, rows)
    child = subprocess.run([sys.executable, '-c', '''
import os
import sqlite3
import sys

db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA cache_size=5')
db.execute('DELETE FROM ' + sys.argv[2])
os._exit(23)
''', database, table], check=False)
    assert child.returncode == 23
    journal = database.with_name(database.name + '-journal')
    assert journal.read_bytes().startswith(bytes.fromhex('d9d505f920a163d7'))
    if operation == 'local-profile':
        with pytest.raises(ValueError, match='База профиля Edging Hub недоступна'):
            Store.verify_profile(database)
        Store.verify_profile(database, recover=True)
    else:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            adapter.verify(tmp_path)
        assert journal.is_file()
        if operation == 'start':
            assert adapter.ready_profile(tmp_path, recover=True)
        else:
            destination = tmp_path / 'snapshot'
            destination.mkdir()
            original = database.read_bytes(), journal.read_bytes()
            database.chmod(0o440)
            try:
                adapter.snapshot(tmp_path, destination, recover=True)
            finally:
                database.chmod(0o660)
            adapter.verify(destination)
            assert (database.read_bytes(), journal.read_bytes()) == original
            with closing(sqlite3.connect(destination / database.name)) as db:
                assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone() == (len(rows),)
            adapter.apply(destination, tmp_path)
            assert adapter.ready_profile(tmp_path)
    assert not journal.exists()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute(f'SELECT COUNT(*) FROM {table}').fetchone() == (len(rows),)


@pytest.mark.parametrize('member', (False, True))
def test_snapshot_preserves_telegram_sidecar_when_its_database_is_missing(tmp_path, member):
    adapter = adapter_module()
    source, snapshot = tmp_path / 'source', tmp_path / 'snapshot'
    if member:
        accounts = Accounts.prepare(source)
        user = provision_profile(accounts, 'second')
        profile = accounts.profile_path(user)
    else:
        Store(source / 'hub.sqlite3')
        profile = source
    sidecar = profile / 'telegram/user.session-wal'
    sidecar.parent.mkdir(exist_ok=True)
    sidecar.write_bytes(b'recovery data')
    snapshot.mkdir()
    with pytest.raises(ValueError, match='Edging Hub database is missing: user.session'):
        adapter.snapshot(source, snapshot)
    assert sidecar.read_bytes() == b'recovery data'
    assert not list(snapshot.iterdir())


def test_snapshot_restores_disabled_account_profile_and_keeps_setup_code_private(tmp_path):
    adapter = adapter_module()
    source, snapshot, target = [tmp_path / folder for folder in ('source', 'snapshot', 'target')]
    accounts = Accounts.prepare(source)
    account = provision_profile(accounts, 'another')
    accounts.set_enabled('another', False)
    profile = accounts.profile_path(account)
    with closing(Store(profile / 'hub.sqlite3').connect()) as db, db:
        db.execute("INSERT INTO presets VALUES ('personal', 1, '{}')")
    telegram = profile / 'telegram'
    telegram.mkdir(exist_ok=True)
    (telegram / 'application.json').write_text(json.dumps(dict(api_id=1, api_hash='fixture')))
    with closing(sqlite3.connect(telegram / 'user.session')) as db, db:
        db.execute('CREATE TABLE sessions (dc_id INTEGER PRIMARY KEY, auth_key BLOB)')
        db.execute("INSERT INTO sessions VALUES (2, X'AB')")
    (telegram / 'dialog-catalog.json').write_text('{}')
    (profile / 'media-cache').mkdir()

    adapter.export_profile(source, snapshot)
    adapter.verify(snapshot)
    adapter.apply(snapshot, target)
    restored = Accounts(target)
    assert not restored.user('another').enabled
    restored_profile = restored.profile_path(account)
    with closing(sqlite3.connect(restored_profile / 'hub.sqlite3')) as db:
        assert db.execute('SELECT id FROM presets').fetchone() == ('personal',)
    with closing(sqlite3.connect(restored_profile / 'telegram/user.session')) as db:
        assert db.execute('SELECT auth_key FROM sessions').fetchone() == (b'\xab',)
    assert not (restored_profile / 'telegram/dialog-catalog.json').exists()
    assert not (restored_profile / 'media-cache').exists()
    assert not (snapshot / 'admin-setup.code').exists()
    assert not (target / 'admin-setup.code').exists()


def test_snapshot_fails_on_incomplete_account_tree(tmp_path):
    adapter = adapter_module()
    accounts = Accounts.prepare(tmp_path)
    account = provision_profile(accounts, 'another')
    (accounts.profile_path(account) / 'hub.sqlite3').unlink()
    with pytest.raises(ValueError, match='Edging Hub database is missing'):
        adapter.verify(tmp_path)


@pytest.mark.parametrize('published', (False, True))
def test_pending_profile_can_be_backed_up_and_retry_activation(tmp_path, published):
    adapter = adapter_module()
    source, snapshot, restored = [tmp_path / name for name in ('source', 'snapshot', 'restored')]
    accounts = Accounts.prepare(source)
    user, code = accounts.add('second')
    if published:
        accounts.prepare_new_profile(user)
    assert not accounts.user('second').profile_ready
    assert accounts.profile_path(user).is_dir() is published
    assert adapter.ready_profile(source)
    adapter.export_profile(source, snapshot)
    adapter.apply(snapshot, restored)
    installed = Accounts(restored)
    assert not installed.user('second').profile_ready
    assert installed.activate('second', code, 'fixture account password') is not None
    assert installed.user('second').profile_ready
    assert adapter.ready_profile(restored)


def test_snapshot_rejects_unregistered_profile_directory(tmp_path):
    adapter = adapter_module()
    Accounts.prepare(tmp_path)
    Store(tmp_path / 'profiles' / ('a' * 32) / 'hub.sqlite3')
    with pytest.raises(ValueError, match='unregistered account profile'):
        adapter.verify(tmp_path)


@pytest.mark.parametrize('marker_present', (False, True))
def test_account_snapshot_cannot_overwrite_a_different_solo_owner(tmp_path, marker_present):
    adapter = adapter_module()
    source, target = [tmp_path / name for name in ('source', 'target')]
    incoming, existing = Accounts.prepare(source), Accounts.prepare(target)
    owner = existing.user('admin')
    assert incoming.user('admin').id != owner.id
    code = existing.setup_file.read_bytes()
    if not marker_present:
        (target / 'accounts-initialized').unlink()
    with pytest.raises(ValueError, match='another Edging Hub owner'):
        adapter.apply(source, target)
    assert Accounts(target).user('admin') == owner
    assert existing.setup_file.read_bytes() == code


def test_restore_cannot_discard_pending_handy_stop(tmp_path):
    adapter = adapter_module()
    live = tmp_path / 'profile'
    source = tmp_path / 'older'
    pending_source = tmp_path / 'pending'
    quarantine = tmp_path / 'quarantine'
    source.mkdir()
    pending_source.mkdir()
    accounts = Accounts.prepare(live)
    user = accounts.user('admin')
    device = accounts.add_device(user.id, 'fixture-device', 'H02_pro', select=True)
    adapter.snapshot(live, source)
    accounts.device_motion(user.id, device.id, True)
    other = accounts.add_device(user.id, 'other-device', 'H01')
    accounts.select_device(user.id, other.id)
    adapter.snapshot(live, pending_source)
    with pytest.raises(ValueError, match='Handy stop is unconfirmed'):
        adapter.apply(source, live)
    assert Accounts(live).device(user.id, device.id).stop_pending
    adapter.apply(pending_source, live)
    assert Accounts(live).device(user.id, device.id).stop_pending
    assert Accounts(live).device(user.id, other.id).selected
    adapter.apply(source, quarantine)
    assert not Accounts(quarantine).device(user.id, device.id).stop_pending


def test_upgrade_preserves_unconfirmed_legacy_device_and_blocks_unsafe_downgrade(tmp_path):
    adapter = adapter_module()
    live = tmp_path / 'profile'
    empty = tmp_path / 'no-device'
    legacy = tmp_path / 'legacy'
    upgraded = tmp_path / 'upgraded'
    empty.mkdir()
    legacy.mkdir()
    accounts = Accounts.prepare(live)
    user = accounts.user('admin')
    adapter.snapshot(live, empty)
    with closing(sqlite3.connect(accounts.path)) as db, db:
        db.execute('DROP TABLE devices')
        db.execute('CREATE TABLE handy_owners (fingerprint TEXT PRIMARY KEY, user_id TEXT NOT NULL UNIQUE '
                   'REFERENCES users(id), connection_key TEXT NOT NULL)')
        db.execute('INSERT INTO handy_owners VALUES (?,?,?)', (digest('fixture-key'), user.id, 'fixture-key'))
        db.execute('PRAGMA user_version=1')
    with pytest.raises(ValueError, match='Handy stop is unconfirmed'):
        adapter.apply(empty, live)
    adapter.snapshot(live, legacy)
    adapter.apply(legacy, live)
    shutil.copytree(legacy, upgraded)
    Accounts.prepare(upgraded)
    adapter.apply(upgraded, live)
    with pytest.raises(ValueError, match='Handy stop is unconfirmed'):
        adapter.apply(legacy, live)
    (device,) = Accounts(live).devices(user.id)
    assert device.selected and device.stop_pending


def test_account_snapshot_requires_verifiable_owner_when_target_registry_is_missing(tmp_path):
    adapter = adapter_module()
    source, target = [tmp_path / name for name in ('source', 'target')]
    Accounts.prepare(source)
    broken = Accounts.prepare(target)
    code = broken.setup_file.read_bytes()
    broken.path.unlink()
    with pytest.raises(ValueError, match='Existing Edging Hub owner cannot be verified'):
        adapter.apply(source, target)
    assert not broken.path.exists()
    assert broken.setup_file.read_bytes() == code


def test_snapshot_rejects_account_path_traversal(tmp_path):
    adapter = adapter_module()
    accounts = Accounts.prepare(tmp_path)
    with accounts.connect() as db:
        db.execute("INSERT INTO users (id, username, owner) VALUES ('../elsewhere', 'another', 0)")
    with pytest.raises(ValueError, match='Invalid Edging Hub account profile identifier'):
        adapter.verify(tmp_path)


def test_snapshot_rejects_redirected_telegram_directory(tmp_path):
    adapter = adapter_module()
    profile = tmp_path / 'profile'
    separate = tmp_path / 'separate'
    Store(profile / 'hub.sqlite3')
    separate.mkdir()
    try:
        (profile / 'telegram').symlink_to(separate, target_is_directory=True)
    except OSError as error:
        if os.name != 'nt':
            raise
        result = subprocess.run(
            ['cmd.exe', '/d', '/c', 'mklink', '/j', profile / 'telegram', separate],
            capture_output=True,
        )
        if result.returncode:
            pytest.skip(f'Unable to create a Windows directory link: {type(error).__name__}')
    with pytest.raises(ValueError, match='Unsafe Edging Hub data path: telegram'):
        adapter.verify(profile)


def test_account_migration_propagates_setup_code_once(tmp_path, monkeypatch):
    adapter = adapter_module()
    live, original, candidate = [tmp_path / folder for folder in ('live', 'original', 'candidate')]
    Store(live / 'hub.sqlite3')
    adapter.export_profile(live, original)
    adapter.export_profile(live, candidate)
    monkeypatch.setattr(adapter, 'release_python', lambda release: sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1]))

    adapter.migrate(tmp_path, candidate)
    adapter.apply(candidate, live)
    code = (live / 'admin-setup.code').read_bytes()
    assert code == (candidate / 'admin-setup.code').read_bytes()
    assert Accounts(live).owner_pending()

    second = tmp_path / 'second'
    adapter.export_profile(live, second)
    adapter.migrate(tmp_path, second)
    adapter.apply(second, live)
    assert (live / 'admin-setup.code').read_bytes() == code

    with pytest.raises(ValueError, match='legacy snapshot'):
        adapter.import_profile(tmp_path, original, live)
    (live / 'accounts-initialized').unlink()
    adapter.apply(original, live)
    assert not (live / 'accounts.sqlite3').exists()
    assert not (live / 'accounts-initialized').exists()
    assert not (live / 'admin-setup.code').exists()


def test_account_migration_updates_all_profiles_and_protects_later_accounts(tmp_path, monkeypatch):
    adapter = adapter_module()
    live, candidate = tmp_path / 'live', tmp_path / 'candidate'
    accounts = Accounts.prepare(live)
    account = provision_profile(accounts, 'another')
    accounts.set_enabled('another', False)
    database = accounts.profile_path(account) / 'hub.sqlite3'
    set_legacy_database(Store(database))
    adapter.export_profile(live, candidate)
    monkeypatch.setattr(adapter, 'release_python', lambda release: sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1]))
    adapter.migrate(tmp_path, candidate)
    with closing(sqlite3.connect(candidate / database.relative_to(live))) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (6,)
        assert db.execute('SELECT account, peer, topic, message FROM pending_reads').fetchone() == ('1', '2', 0, 3)

    later, _ = accounts.add('recent')
    with pytest.raises(ValueError, match='Existing accounts would be lost'):
        adapter.apply(candidate, live)
    assert accounts.user(later.username) == later
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (3,)


def test_old_release_migrates_legacy_data_and_rejects_account_data(tmp_path, monkeypatch):
    adapter = adapter_module()
    release_package = tmp_path / 'legacy-release' / 'edging_hub'
    release_package.mkdir(parents=True)
    project_package = Path(__file__).resolve().parents[1] / 'edging_hub'
    for module in ('__init__.py', 'store.py', 'presets.py', 'handy.py'):
        shutil.copyfile(project_package / module, release_package / module)
    monkeypatch.setattr(adapter, 'release_python', lambda release: sys.executable)
    monkeypatch.delenv('PYTHONPATH', raising=False)
    candidate = tmp_path / 'profile'
    Store(candidate / 'hub.sqlite3')
    adapter.migrate(release_package.parent, candidate)
    assert not (candidate / 'accounts.sqlite3').exists()
    Accounts.prepare(candidate)
    with pytest.raises(subprocess.CalledProcessError):
        adapter.migrate(release_package.parent, candidate)
    assert (candidate / 'accounts.sqlite3').is_file()


@pytest.mark.parametrize(('health', 'live', 'allowed', 'queries'), [
    ({'active_game': True}, None, False, ['/api/health']),
    ({'active_game': False}, None, True, ['/api/health']),
    ({'active_game': 0}, None, False, ['/api/health']),
    ({}, {'id': None, 'preset': None}, True, ['/api/health', '/api/live']),
    ({}, {'id': 'active', 'preset': 'preset'}, False, ['/api/health', '/api/live']),
])
def test_can_stop_checks_account_game_aggregate_and_legacy_compatibility(
    tmp_path, monkeypatch, health, live, allowed, queries
):
    adapter = adapter_module()
    Store(tmp_path / 'hub.sqlite3')
    observed = []

    def read_status(path):
        observed.append(path)
        return {'service': 'edging_hub', 'status': 'ok', **health} if path == '/api/health' else live

    monkeypatch.setattr(adapter, 'read_status', read_status)
    assert adapter.can_stop(tmp_path) is allowed
    assert observed == queries


@pytest.mark.parametrize('accounts', [False, True])
def test_start_passes_optional_handy_credential_only_for_accounts(tmp_path, monkeypatch, accounts):
    adapter = adapter_module()
    profile = tmp_path / 'profile'
    Store(profile / 'hub.sqlite3')
    if accounts:
        Accounts.prepare(profile)
    credential = tmp_path / 'handy-credential.json'
    credential.write_text('{"application_id":"fixture"}')
    monkeypatch.setattr(adapter, 'HANDY_CREDENTIAL', credential)
    monkeypatch.setenv('PULL_CD_DATA', str(profile))
    monkeypatch.setenv('PULL_CD_HEALTH_URL', 'http://127.0.0.1:18764/api/health')
    monkeypatch.setattr(sys, 'argv', ['adapter.py', 'start', str(tmp_path / 'release')])
    received = []
    monkeypatch.setattr(adapter.os, 'execv', lambda executable, args: received.extend(args))
    assert adapter.main() == 0
    assert ('--handy-credential-file' in received) is accounts
    assert (str(credential) in received) is accounts


@pytest.mark.parametrize('operation', [('can-stop',), ('start', 'release')])
@pytest.mark.parametrize('empty_file', [False, True])
def test_managed_profile_does_not_start_or_stop_without_database(tmp_path, monkeypatch, operation, empty_file):
    adapter = adapter_module()
    monkeypatch.setenv('PULL_CD_DATA', str(tmp_path))
    if empty_file:
        (tmp_path / 'hub.sqlite3').touch()
    monkeypatch.setattr(sys, 'argv', ['adapter.py', *operation])
    assert adapter.main() == 75


def test_managed_store_never_recreates_a_database_after_loss(tmp_path):
    path = tmp_path / 'hub.sqlite3'
    Store(path)
    store = Store(path, create=False)
    path.unlink()
    with pytest.raises(sqlite3.OperationalError):
        store.pending_reads()
    with pytest.raises(sqlite3.OperationalError):
        Store(path, create=False)
    assert not path.exists()


def test_manual_export_rejects_a_nonexistent_profile(tmp_path):
    adapter = adapter_module()
    path = tmp_path / 'export'
    with pytest.raises(ValueError, match='Edging Hub database is missing'):
        adapter.export_profile(tmp_path / 'missing', path)
    assert not path.exists()


def test_manual_import_migrates_legacy_profile_before_replacement(tmp_path, monkeypatch):
    adapter = adapter_module()
    source, exported, target = [tmp_path / folder for folder in ('legacy', 'export', 'target')]
    set_legacy_database(Store(source / 'hub.sqlite3'))
    adapter.export_profile(source, exported)
    monkeypatch.setattr(adapter, 'release_python', lambda release: sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[1]))
    adapter.import_profile(tmp_path, exported, target)
    with closing(sqlite3.connect(target / 'hub.sqlite3')) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (6,)
        assert db.execute('SELECT account, peer, topic, message FROM pending_reads').fetchone() == ('1','2',0,3)
    with closing(sqlite3.connect(exported / 'hub.sqlite3')) as db, db:
        assert db.execute('PRAGMA user_version').fetchone() == (3,)
        db.execute('PRAGMA user_version=7')
    with pytest.raises(ValueError, match='Unsupported Edging Hub database version'):
        adapter.import_profile(tmp_path, exported, target)
    with closing(sqlite3.connect(target / 'hub.sqlite3')) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (6,)


def test_health_reports_running_release(tmp_path, monkeypatch):
    revision = 'a' * 40
    accounts = Accounts.prepare(tmp_path)
    monkeypatch.setenv('PULL_CD_REVISION', revision)
    with TestClient(create_account_app(accounts), base_url='http://localhost') as client:
        assert client.get('/api/health').json() == {'service': 'edging_hub', 'stage': 4, 'status': 'ok',
                                                   'revision': revision, 'account_mode': 'managed',
                                                   'active_game': False}


def test_deploy_fence_blocks_new_game_but_preserves_readiness(tmp_path, monkeypatch):
    fcntl = pytest.importorskip('fcntl')
    monkeypatch.setenv('PULL_CD_REVISION', 'a' * 40)
    url = 'http://localhost'
    Store(tmp_path / 'hub.sqlite3')
    with TestClient(create_app(tmp_path / 'hub.sqlite3'), base_url=url) as client:
        preset = client.post('/api/presets', json=client.get('/api/defaults').json()).json()['id']
        with client.websocket_connect('ws://localhost/api/live/ws', headers={'Origin': url}) as socket:
            ticket = socket.receive_json()['ticket']
            command = dict(ticket=ticket, action='play', command_id='start', preset=preset)
            with (tmp_path / '.game-start.lock').open('a') as fence:
                fcntl.flock(fence, fcntl.LOCK_EX)
                assert client.post('/api/live', json=command).status_code == 503
                assert client.get('/api/live').json() == {'id': None, 'preset': None}
                assert client.get('/api/health').status_code == 200
            assert client.post('/api/live', json=command).status_code == 200
            assert client.get('/api/live').json()['id']
