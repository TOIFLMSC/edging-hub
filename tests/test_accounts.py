import asyncio
from contextlib import closing, contextmanager
from pathlib import Path
import sqlite3

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from edging_hub.account_app import ACCOUNT_PROTOCOL, COOKIE as COOKIE_PREFIX, create_account_app
from edging_hub.account_handy import AccountHandy, read_handy_credential
from edging_hub.accounts import Accounts, password_hash, private_file
from edging_hub.handy_cloud import HandyCloudError
from edging_hub.live import GAME_UI_PROTOCOL
from edging_hub.presets import Preset, SettingsInput
from edging_hub.store import Store


ORIGIN = "http://localhost"
HEADERS = {"origin": ORIGIN}
LIVE = "ws://localhost/api/live/ws"
PASSWORD = "a long test password"
COOKIE = COOKIE_PREFIX + "_80"
ADMIN_PROTOCOLS = [ACCOUNT_PROTOCOL + "admin"]


def test_legacy_profile_is_bound_to_admin_and_other_users_are_isolated(tmp_path):
    legacy = Store(tmp_path / "hub.sqlite3")
    saved = legacy.save(Preset(name="Старый пресет"))
    legacy.settings(SettingsInput(max_bpm=240))
    legacy.record_game("legacy-game", {"reason": "denial", "elapsed": 300}, [],
                       plan={"preset": {"name": saved["name"]}, "targets": {}, "nominal": 300})
    accounts = Accounts.prepare(tmp_path)
    code = accounts.setup_file.read_text().strip()
    app = create_account_app(accounts)

    with TestClient(app, base_url=ORIGIN) as admin:
        assert admin.get("/api/presets").status_code == 401
        response = admin.post("/api/auth/activate", headers=HEADERS,
                              json={"username": "admin", "code": code, "password": PASSWORD})
        assert response.status_code == 200
        assert "httponly" in response.headers["set-cookie"].lower()
        assert not accounts.setup_file.exists()
        assert admin.get("/api/presets").json()[0]["id"] == saved["id"]
        assert admin.get("/api/settings").json()["max_bpm"] == 240
        assert admin.get("/api/history/legacy-game").json()["nominal"] == 300
        created = admin.post("/api/auth/users", headers=HEADERS, json={"username": "second"})
        assert created.status_code == 201
        owner_cookie = admin.cookies.get(COOKIE)
        admin.cookies.clear()
        assert admin.post("/api/auth/activate", headers=HEADERS,
                          json={"username": "second", "code": created.json()["code"], "password": PASSWORD}).status_code == 200
        guest_cookie = admin.cookies.get(COOKIE)
        assert admin.get("/api/presets").json() == []
        assert admin.get("/api/history").json() == []
        assert admin.get("/api/history/legacy-game").status_code == 404
        assert admin.put("/api/settings", headers=HEADERS, json={"max_bpm": 120}).json()["max_bpm"] == 120
        assert admin.get("/api/presets", headers={"X-Edging-Hub-Account": "admin"}).status_code == 401
        assert admin.post("/api/auth/logout", headers={**HEADERS, "X-Edging-Hub-Account": "admin"},
                          json={}).status_code == 401
        assert admin.get("/api/presets").status_code == 200
        assert admin.get(f"/api/presets/{saved['id']}/duration-estimate").status_code == 404
        assert admin.get("/api/auth/users").status_code == 403
        assert admin.post("/api/auth/logout", headers={"origin": "http://foreign.test"}, json={}).status_code == 403
        admin.cookies.clear()
        admin.cookies.set(COOKIE, owner_cookie)
        assert admin.post("/api/auth/users/second/disable", headers=HEADERS, json={}).status_code == 200
        assert admin.get("/api/presets").json()[0]["id"] == saved["id"]
        assert admin.get("/api/settings").json()["max_bpm"] == 240
        admin.cookies.clear()
        admin.cookies.set(COOKIE, guest_cookie)
        assert admin.get("/api/presets").status_code == 401

    restored = Accounts(tmp_path)
    assert restored.profile_path(restored.user("admin")) == tmp_path
    assert restored.profile_path(restored.user("second")) != tmp_path


def test_rejects_replay_and_requires_same_origin_for_auth(tmp_path):
    Store(tmp_path / "hub.sqlite3")
    accounts = Accounts.prepare(tmp_path)
    code = accounts.setup_file.read_text().strip()
    data = {"username": "admin", "code": code, "password": PASSWORD}
    with TestClient(create_account_app(accounts), base_url=ORIGIN) as client:
        assert client.post("/api/auth/activate", json=data).status_code == 403
        assert client.post("/api/auth/activate", headers=HEADERS, json=data).status_code == 200
        assert client.post("/api/auth/activate", headers=HEADERS, json=data).status_code == 401
        assert client.post("/api/auth/logout", headers=HEADERS, json={}).status_code == 200
        assert client.get("/api/settings").status_code == 401
        assert client.post("/api/auth/login", headers=HEADERS,
                           json={"username": "admin", "password": PASSWORD}).status_code == 200


def test_missing_registry_does_not_reassign_legacy_profile(tmp_path):
    store = Store(tmp_path / "hub.sqlite3")
    store.save(Preset(name="Рабочие данные"))
    telegram = tmp_path / "telegram"
    telegram.mkdir()
    session = telegram / "client.session"
    session.write_bytes(b"synthetic legacy session")
    accounts = Accounts.prepare(tmp_path)
    accounts.path.unlink()
    with pytest.raises(ValueError, match="Реестр учёток утрачен"):
        Accounts.prepare(tmp_path)
    assert session.read_bytes() == b"synthetic legacy session"
    assert store.list()[0]["name"] == "Рабочие данные"


@pytest.mark.parametrize("legacy_exists", (False, True))
def test_copy_with_user_profiles_requires_its_accounts_registry(tmp_path, legacy_exists):
    database = tmp_path / "hub.sqlite3"
    if legacy_exists:
        Store(database).save(Preset(name="Данные владельца"))
    member = Store(tmp_path / "profiles" / ("a" * 32) / "hub.sqlite3")
    member.save(Preset(name="Отдельный профиль"))
    with pytest.raises(ValueError, match="Реестр учёток утрачен"):
        Accounts.prepare(tmp_path)
    assert database.exists() is legacy_exists
    assert not (tmp_path / "accounts.sqlite3").exists()
    assert member.list()[0]["name"] == "Отдельный профиль"


def test_registry_sidecar_does_not_authorize_reassignment(tmp_path):
    Store(tmp_path / "hub.sqlite3")
    (tmp_path / "accounts.sqlite3-wal").touch()
    with pytest.raises(ValueError, match="Реестр учёток утрачен"):
        Accounts.prepare(tmp_path)
    assert not (tmp_path / "accounts.sqlite3").exists()


@pytest.mark.parametrize("trace", ("hub.sqlite3", "telegram/user.session", "media-cache", "hub.sqlite3-wal", "admin-setup.code"))
def test_first_upgrade_rejects_missing_or_empty_legacy_data(tmp_path, trace):
    database = tmp_path / "hub.sqlite3"
    file = tmp_path / trace
    if trace == "media-cache":
        file.mkdir()
    else:
        file.parent.mkdir(exist_ok=True)
        file.touch()
    with pytest.raises(ValueError, match="Восстановите резервную копию"):
        Accounts.prepare(tmp_path)
    assert database.exists() == (trace == "hub.sqlite3")
    assert not (tmp_path / "accounts.sqlite3").exists()


def test_unrelated_sqlite_is_not_treated_as_a_profile(tmp_path):
    database = tmp_path / "hub.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE unrelated(id INTEGER PRIMARY KEY)")
        db.execute("PRAGMA user_version=6")
    before = database.read_bytes()
    with pytest.raises(ValueError, match="Восстановите резервную копию"):
        Accounts.prepare(tmp_path)
    assert database.read_bytes() == before
    assert not (tmp_path / "accounts.sqlite3").exists()


def test_corruption_in_an_existing_profile_table_blocks_migration(tmp_path):
    database = tmp_path / "hub.sqlite3"
    Store(database).save(Preset(name="Старые данные"))
    with closing(sqlite3.connect(database)) as db:
        size, = db.execute("PRAGMA page_size").fetchone()
        page, = db.execute("SELECT rootpage FROM sqlite_schema WHERE name='presets'").fetchone()
    with database.open("r+b") as encoded:
        encoded.seek((page - 1) * size)
        encoded.write(b"\xff")
    before = database.read_bytes()
    with pytest.raises(ValueError, match="Восстановите резервную копию"):
        Accounts.prepare(tmp_path)
    assert database.read_bytes() == before
    assert not (tmp_path / "accounts.sqlite3").exists()


def test_interrupted_code_write_can_retry_initial_setup(tmp_path, monkeypatch):
    original = Store(tmp_path / "hub.sqlite3").save(Preset(name="Данные владельца"))

    def fail_setup(path, value):
        if path.name == "admin-setup.code":
            raise OSError("fixture setup write failed")
        private_file(path, value)

    with monkeypatch.context() as interrupted:
        interrupted.setattr("edging_hub.accounts.private_file", fail_setup)
        with pytest.raises(OSError, match="fixture setup write failed"):
            Accounts.prepare(tmp_path)
    assert not (tmp_path / "accounts.sqlite3").exists()
    accounts = Accounts.prepare(tmp_path)
    assert accounts.activate("admin", accounts.setup_file.read_text().strip(), PASSWORD) is not None
    assert Store(tmp_path / "hub.sqlite3").list()[0]["id"] == original["id"]


def test_interrupted_empty_profile_creation_can_retry(tmp_path, monkeypatch):
    def incomplete_database(path):
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE presets (id TEXT PRIMARY KEY)")
        raise sqlite3.OperationalError("fixture schema write failed")

    with monkeypatch.context() as interrupted:
        interrupted.setattr("edging_hub.accounts.Store", incomplete_database)
        with pytest.raises(sqlite3.OperationalError, match="fixture schema write failed"):
            Accounts.prepare(tmp_path)
    assert not (tmp_path / "hub.sqlite3").exists()
    assert not (tmp_path / "accounts.sqlite3").exists()
    accounts = Accounts.prepare(tmp_path)
    assert accounts.owner_pending()
    assert Store(tmp_path / "hub.sqlite3").list() == []


def test_failed_activation_commit_keeps_the_original_setup_code(tmp_path, monkeypatch):
    accounts = Accounts.prepare(tmp_path)
    code = accounts.setup_file.read_text().strip()
    connect = accounts.connect

    @contextmanager
    def fail_commit():
        with connect() as db:
            yield db
            if db.in_transaction and db.execute("SELECT password FROM users WHERE owner=1").fetchone()[0]:
                raise sqlite3.OperationalError("fixture commit failed")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(accounts, "connect", fail_commit)
        with pytest.raises(sqlite3.OperationalError, match="fixture commit failed"):
            accounts.activate("admin", code, PASSWORD)
    assert accounts.owner_pending()
    assert accounts.setup_file.read_text().strip() == code
    assert accounts.activate("admin", code, PASSWORD) is not None


def test_verified_account_does_not_recreate_an_empty_profile(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    database = tmp_path / "hub.sqlite3"
    database.write_bytes(b"")
    with pytest.raises(HTTPException, match="503:.*Восстановите резервную копию"):
        with TestClient(create_account_app(accounts), base_url=ORIGIN):
            pytest.fail("An empty profile was opened and initialized")
    assert database.stat().st_size == 0


def test_create_user_under_existing_profiles_directory_and_cleanup_on_error(tmp_path, monkeypatch):
    accounts = Accounts.prepare(tmp_path)
    root = tmp_path / "profiles"
    root.mkdir()
    chmod = Path.chmod

    def owner_only(path, mode):
        if path == root:
            raise PermissionError("profiles belongs to the backup user")
        chmod(path, mode)

    def unavailable(*_args):
        raise OSError("fixture disk error")

    monkeypatch.setattr(Path, "chmod", owner_only)
    user, code = accounts.add("second")
    with monkeypatch.context() as failed:
        failed.setattr("edging_hub.accounts.Store", unavailable)
        with pytest.raises(OSError, match="fixture disk error"):
            accounts.activate("second", code, PASSWORD)
    assert list(root.iterdir()) == []
    assert not accounts.user("second").profile_ready
    assert accounts.activate("second", code, PASSWORD) is not None
    assert (accounts.profile_path(user) / "hub.sqlite3").is_file()


def test_approved_https_origin_supports_account_profile_and_live_websocket(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    public = "https://hub.example.test"
    app = create_account_app(accounts, public_origin=public)
    headers = {"origin": public}
    live = "wss://hub.example.test/api/live/ws"
    with TestClient(app, base_url=public) as browser:
        assert browser.get("/api/settings").status_code == 401
        code = accounts.setup_file.read_text().strip()
        activated = browser.post("/api/auth/activate", headers=headers,
                                 json={"username": "admin", "code": code, "password": PASSWORD})
        assert activated.status_code == 200
        assert {"secure", "httponly", "samesite=strict"} <= set(
            activated.headers["set-cookie"].lower().split("; "))
        assert browser.put("/api/settings", headers=headers, json={"max_bpm": 120}).status_code == 200
        foreign = {"origin": "https://hub-test.example.test"}
        assert browser.put("/api/settings", headers=foreign, json={"max_bpm": 240}).status_code == 403
        assert browser.get("/api/settings").json()["max_bpm"] == 120
        with pytest.raises(WebSocketDisconnect) as refused, browser.websocket_connect(
                live, headers=foreign, subprotocols=ADMIN_PROTOCOLS):
            pytest.fail("A foreign secure origin was accepted")
        assert refused.value.code == 1008
        with browser.websocket_connect(live, headers=headers, subprotocols=ADMIN_PROTOCOLS) as socket:
            assert socket.receive_json()["ticket"]
        assert browser.get("/api/health", headers={"host": "outside.invalid"}).status_code == 400
        assert browser.get("http://hub.example.test/api/health").status_code == 400
        assert browser.get("http://127.0.0.1/api/health").status_code == 200


def test_websocket_requires_session_and_disconnects_when_access_is_revoked(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    with TestClient(create_account_app(accounts), base_url=ORIGIN) as client:
        with pytest.raises(WebSocketDisconnect) as refused, client.websocket_connect(
                LIVE, headers=dict(HEADERS), subprotocols=ADMIN_PROTOCOLS):
            pytest.fail("Unauthenticated WebSocket was accepted")
        assert refused.value.code == 1008
        code = accounts.setup_file.read_text().strip()
        assert client.post("/api/auth/activate", headers=HEADERS,
                           json={"username": "admin", "code": code, "password": PASSWORD}).status_code == 200
        with pytest.raises(WebSocketDisconnect) as foreign, client.websocket_connect(
                LIVE, headers={"origin": "http://unrelated.test"}, subprotocols=ADMIN_PROTOCOLS):
            pytest.fail("Cross-origin WebSocket was accepted")
        assert foreign.value.code == 1008
        with pytest.raises(WebSocketDisconnect) as stale, client.websocket_connect(
                LIVE, headers=dict(HEADERS), subprotocols=[ACCOUNT_PROTOCOL + "other"]):
            pytest.fail("A WebSocket from another account view was accepted")
        assert stale.value.code == 1008
        with client.websocket_connect(LIVE, headers=dict(HEADERS), subprotocols=ADMIN_PROTOCOLS) as live:
            assert live.accepted_subprotocol == ADMIN_PROTOCOLS[0]
            assert live.receive_json()["ticket"]
            assert client.post("/api/auth/logout", headers=HEADERS, json={}).status_code == 200
            with pytest.raises(WebSocketDisconnect) as revoked:
                while True:
                    live.receive_json()
            assert revoked.value.code == 1008


@pytest.mark.parametrize("pause", (False, True))
def test_disable_revokes_access_and_settles_the_current_game(tmp_path, pause):
    accounts = Accounts.prepare(tmp_path)
    _, owner_token = accounts.activate("admin", accounts.setup_file.read_text().strip(), PASSWORD)
    player, code = accounts.add("player")
    _, player_token = accounts.activate("player", code, PASSWORD)
    store = Store(accounts.profile_path(player) / "hub.sqlite3")
    preset = store.save(Preset(name="Пресет игрока"))
    with TestClient(create_account_app(accounts), base_url=ORIGIN) as client:
        client.cookies.set(COOKIE, player_token)
        with client.websocket_connect(LIVE, headers=dict(HEADERS), subprotocols=[ACCOUNT_PROTOCOL + "player"]) as live:
            ticket = live.receive_json()["ticket"]
            started = client.post("/api/live", headers=HEADERS, json=dict(
                ticket=ticket, action="play", command_id="start", preset=preset["id"], ui_protocol=GAME_UI_PROTOCOL))
            assert started.status_code == 200
            assert client.get("/api/health").json()["active_game"] is True
            if pause:
                paused = client.post("/api/live", headers=HEADERS, json=dict(
                    ticket=ticket, action="pause", command_id="pause", game=started.json()["id"]))
                assert paused.json()["phase"] == "paused"
            client.cookies.set(COOKIE, owner_token)
            assert client.post("/api/auth/users/player/disable", headers=HEADERS, json={}).status_code == 200
            assert client.get("/api/health").json()["active_game"] is False
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    live.receive_json()
            assert closed.value.code == 1008
        client.cookies.set(COOKIE, player_token)
        assert client.get("/api/history").status_code == 401
        assert store.history()[0]["reason"] == "access_revoked"


def test_loopback_installations_use_different_session_cookies(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    _, issued = accounts.activate("admin", accounts.setup_file.read_text().strip(), PASSWORD)
    with TestClient(create_account_app(accounts), base_url="http://localhost:8765") as client:
        client.cookies.set(COOKIE_PREFIX + "_18764", issued)
        assert client.get("/api/settings").status_code == 401
        assert client.post("/api/auth/login", headers={"origin": "http://localhost:8765"},
                           json={"username": "admin", "password": PASSWORD}).status_code == 200
        assert client.cookies.get(COOKIE_PREFIX + "_18764") == issued
        assert client.cookies.get(COOKIE_PREFIX + "_8765")
        assert client.get("/api/settings").status_code == 200


def test_password_change_and_offline_reset_revoke_previous_sessions(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    code = accounts.setup_file.read_text().strip()
    new_password = "another long test password"
    with TestClient(create_account_app(accounts), base_url=ORIGIN) as client:
        activated = client.post("/api/auth/activate", headers=HEADERS,
                                json={"username": "admin", "code": code, "password": PASSWORD})
        assert activated.status_code == 200
        original = client.cookies.get(COOKIE)
        changed = client.post("/api/auth/password", headers=HEADERS,
                              json={"current": PASSWORD, "password": new_password})
        assert changed.status_code == 200
        assert accounts.session(original) is None
        assert client.get("/api/settings").status_code == 200
        assert client.post("/api/auth/login", headers=HEADERS,
                           json={"username": "admin", "password": PASSWORD}).status_code == 401
        accounts.reset("admin", offline=True)
        assert client.get("/api/settings").status_code == 401
        assert accounts.setup_file.read_text().strip() != code


def test_concurrent_logout_cannot_be_undone_by_an_inflight_password_change(tmp_path, monkeypatch):
    accounts = Accounts.prepare(tmp_path)
    owner, prior = accounts.activate("admin", accounts.setup_file.read_text().strip(), PASSWORD)
    new_password = "another long test password"

    def logout_during_password_hash(password, salt=None):
        if password == new_password:
            accounts.logout(prior)
        return password_hash(password, salt)

    monkeypatch.setattr("edging_hub.accounts.password_hash", logout_during_password_hash)
    assert accounts.change_password(owner, prior, PASSWORD, new_password) is None
    assert accounts.session(prior) is None
    assert accounts.login("admin", PASSWORD) is not None


def test_handy_credential_stays_server_side_and_a_device_has_one_owner(tmp_path):
    class MockCloud:
        def __init__(self):
            self.calls = []
            self.device_version = ("4.4.0", "H01")
            self.client_factory = lambda credentials: credentials

        async def device_info(self, credentials):
            self.calls.append((credentials.connection_key.get_secret_value(), credentials.api_key.get_secret_value()))
            return self.device_version

        async def configure(self, credentials, *, stroke=None):
            self.calls.append((credentials.connection_key.get_secret_value(), credentials.api_key.get_secret_value()))

        def set_stroke(self, stroke):
            self.stroke = stroke

    accounts = Accounts.prepare(tmp_path)
    owner = accounts.user("admin")
    other, _ = accounts.add("other")
    path = tmp_path / "handy-credential.json"
    path.write_text('{"application_id":"mock-application"}', encoding="utf-8")
    credential = read_handy_credential(path)
    installation = AccountHandy(accounts, credential)
    first = installation.for_account(owner.id)
    second = installation.for_account(other.id)
    cloud = MockCloud()
    settings = Store(tmp_path / "hub.sqlite3").settings()
    device = asyncio.run(first.pair(cloud, SecretStr("mock-device"), settings))
    assert cloud.calls == [("mock-device", "mock-application")]
    with pytest.raises(HandyCloudError, match="другой учётной записью"):
        asyncio.run(second.pair(cloud, SecretStr("mock-device"), settings))
    assert len(cloud.calls) == 1
    assert second.status()["saved_connection_key"] is False
    accounts.select_device(owner.id, device.id)
    restarted = AccountHandy(Accounts(tmp_path), credential).for_account(owner.id)
    asyncio.run(restarted.configure(cloud))
    assert cloud.calls[0] == cloud.calls[1]
    assert restarted.status() == {"managed_credentials": True, "application_configured": True,
                                  "saved_connection_key": True}
