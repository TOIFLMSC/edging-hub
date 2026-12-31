import asyncio
import sqlite3

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from edging_hub.account_app import create_account_app
from edging_hub.accounts import Accounts, REGISTRY, digest
from edging_hub.handy import StrokeRange
from edging_hub.handy_cloud import CloudHandy, HANDY_PRO_ENVELOPE, MAX_UNCALIBRATED_BPM
from edging_hub.presets import Settings
from edging_hub.store import Store
from cloud_handy_fixture import MockCloud


def test_civet_catalog_persists_only_preference_and_respects_profile_access(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    origin = "http://localhost"
    path = "/api/devices/civet"
    owner = accounts.user("admin")
    db = accounts.profile_path(owner) / "hub.sqlite3"
    with TestClient(create_account_app(accounts), base_url=origin, headers={"Origin": origin}) as client:
        assert client.put(path, json={"enabled": True}).status_code == 401
        assert client.post("/api/auth/activate", json={
            "username": "admin", "code": accounts.setup_file.read_text().strip(), "password": "fixture owner password",
        }).is_success
        assert client.get("/api/devices").json()["civet"] == {"saved": False, "enabled": False}
        assert client.put(path, json={"enabled": True, "id": "raw-id"}).status_code == 422
        assert client.put(path, json={"enabled": True}).is_success
        assert Store(db).civet_device() == {"saved": True, "enabled": True}
        assert client.put(path, json={"enabled": False}).is_success
        assert Store(db).civet_device() == {"saved": True, "enabled": False}
        assert client.request("DELETE", path, json={}).is_success
        assert not Store(db).civet_device()["saved"]
        _, code = accounts.add("other")
        assert client.post("/api/auth/activate", json={
            "username": "other", "code": code, "password": "fixture member password",
        }).is_success
        assert client.get("/api/devices").json()["civet"] is None
        assert client.put(path, json={"enabled": True}).status_code == 403


def test_device_catalog_migrates_saved_handy_and_independent_settings(tmp_path):
    accounts = Accounts.prepare(tmp_path)
    owner = accounts.user("admin")
    with sqlite3.connect(tmp_path / REGISTRY) as db:
        db.execute("DROP TABLE IF EXISTS devices")
        db.execute("CREATE TABLE IF NOT EXISTS handy_owners (fingerprint TEXT PRIMARY KEY, "
                   "user_id TEXT NOT NULL UNIQUE REFERENCES users(id), connection_key TEXT NOT NULL)")
        db.execute("INSERT INTO handy_owners VALUES (?,?,?)", (digest("legacy-key"), owner.id, "legacy-key"))
        db.execute("PRAGMA user_version=1")
    store = Store(accounts.profile_path(owner) / "hub.sqlite3")
    store.settings(Settings(max_bpm=211, handy_stroke=StrokeRange(lower=10, upper=80)))

    accounts = Accounts.prepare(tmp_path)
    (first,) = accounts.devices(owner.id)
    assert first.selected and first.max_bpm == 211
    assert first.stroke == StrokeRange(lower=10, upper=80)
    assert accounts.handy_key(owner.id) == "legacy-key"
    assert first.stop_pending
    assert not accounts.remove_device(owner.id, first.id)

    second = accounts.add_device(owner.id, "mock-pro", "H02_pro")
    assert not second.selected
    assert accounts.add_device(owner.id, "mock-pro", "H02_pro").id == second.id
    accounts.update_device(owner.id, second.id, stroke=StrokeRange(lower=5, upper=90), max_bpm=170)
    assert accounts.select_device(owner.id, second.id).selected
    assert accounts.device(owner.id, first.id).stop_pending
    other, _ = accounts.add("other")
    assert accounts.devices(other.id) == []
    assert accounts.device(other.id, second.id) is None
    with pytest.raises(sqlite3.IntegrityError):
        accounts.add_device(other.id, "mock-pro", "H02_pro")

    accounts = Accounts.prepare(tmp_path)
    assert accounts.handy_key(owner.id) == "mock-pro"
    assert accounts.device(owner.id, second.id).max_bpm == 170
    assert accounts.device(owner.id, first.id).max_bpm == 211
    accounts.device_motion(owner.id, second.id, True)
    accounts = Accounts.prepare(tmp_path)
    assert accounts.device(owner.id, second.id).stop_pending
    assert not accounts.remove_device(owner.id, second.id)
    assert accounts.select_device(owner.id, first.id).selected
    assert accounts.device(owner.id, second.id).stop_pending
    accounts.select_device(owner.id, second.id)
    accounts.device_motion(owner.id, second.id, False)
    accounts.remove_device(owner.id, second.id)
    assert accounts.handy_key(owner.id) is None
    assert len(accounts.devices(owner.id)) == 1
    assert "legacy-key" not in str(first.view())


@pytest.mark.parametrize("motion_was_sent", [False, True])
def test_catalog_selects_reconnects_and_edits_two_distinct_handys(tmp_path, motion_was_sent):
    accounts = Accounts.prepare(tmp_path)
    calls = []
    mode = 7
    now = [100.]

    class DeviceCloud(MockCloud):
        def __init__(self, credentials):
            super().__init__()
            key = credentials.connection_key.get_secret_value()
            self.info = {"fw_version": "4.3.0", "hw_model_name": key}
            self.stroke_window |= {"min_absolute": 5, "max_absolute": 119.326}

        async def request(self, method, path, body=None):
            calls.append((self.info["hw_model_name"], method, path))
            if path == "/mode":
                return {"mode": mode}
            if path == "/slider/state":
                return {"speed_absolute": 0.0, "position": 0.2}
            return await super().request(method, path, body)

    cloud = CloudHandy(client_factory=DeviceCloud, clock=lambda: now[0])
    app = create_account_app(accounts, installation_key=SecretStr("fixture-application"), cloud_factory=lambda: cloud)
    origin = "http://localhost"
    setup = accounts.setup_file.read_text().strip()
    with TestClient(app, base_url=origin, headers={"Origin": origin}) as client:
        assert client.get("/api/devices").status_code == 401
        assert client.post("/api/auth/activate", json={
            "username": "admin", "code": setup, "password": "fixture catalog password",
        }).is_success
        default_stroke = client.get("/api/handy").json()["stroke"]
        one = client.post("/api/devices/handy", json={"connection_key": "H01"}).json()
        two = client.post("/api/devices/handy", json={"connection_key": "H02_pro"}).json()
        assert one["model"] == "H01" and two["model"] == "H02_pro"
        assert {call[1] for call in calls} == {"GET"}
        assert len({one["id"], two["id"]}) == 2
        assert "connection_key" not in client.get("/api/devices").text
        assert client.post(f"/api/devices/{one['id']}/select", json={}).is_success
        admin = accounts.user("admin")
        accounts.device_motion(admin.id, one["id"], True)
        before_switch = len(calls)
        assert client.post(f"/api/devices/{two['id']}/select", json={}).is_success
        now[0] += 8
        connected = client.post(f"/api/devices/{two['id']}/connect", json={})
        assert connected.is_success and connected.json()["ready"]
        assert all(model == "H02_pro" for model, _, _ in calls[before_switch:])
        assert all(path not in {"/hsp/setup", "/hsp/play", "/hsp/add"} for _, _, path in calls[before_switch:])
        assert client.post(f"/api/devices/{two['id']}/disconnect", json={}).is_success
        assert not client.get("/api/handy").json()["ready"]
        assert client.get("/api/handy").json()["device"] is None
        assert any(device["id"] == two["id"] for device in client.get("/api/devices").json()["devices"])
        assert client.post(f"/api/devices/{two['id']}/connect", json={}).json()["ready"]
        assert accounts.device(admin.id, one["id"]).stop_pending
        assert client.post(f"/api/devices/{one['id']}/select", json={}).is_success
        before = client.post("/api/handy/cloud/reconnect", json={"device": one["id"], "connection": None}).json()
        assert before["ready"] and before["device"]["id"] == one["id"]
        assert not accounts.device(admin.id, one["id"]).stop_pending
        assert ("H01", "PUT", "/hsp/stop") in calls
        device_url = f"/api/devices/{two['id']}"
        assert client.patch(device_url, json={"max_bpm": 54}).is_success
        assert client.patch(device_url, json={"stroke": {"lower": 20, "upper": 75}}).json()["max_bpm"] == 54
        assert client.patch(device_url, json={"max_bpm": 52}).json()["stroke"] == {"lower": 20, "upper": 75}
        assert client.patch(device_url, json={"label": " Pro у стола "}).json()["label"] == "Pro у стола"
        if motion_was_sent:
            accounts.device_motion(admin.id, one["id"], True)
        cloud.unconfirmed = True
        cloud.verify_at = now[0] + 5
        assert client.post(f"/api/devices/{two['id']}/select", json={}).status_code == 409
        cloud.verify_at = None
        assert client.post(f"/api/devices/{two['id']}/select", json={}).is_success
        assert not cloud.unconfirmed
        assert accounts.device(admin.id, one["id"]).stop_pending is motion_was_sent
        assert not client.get("/api/handy").json()["ready"]
        stale = client.post("/api/handy/cloud/reconnect",
                            json={"device": one["id"], "connection": before["connection_id"]})
        assert stale.status_code == 409
        binding = {"device": two["id"], "connection": None}
        before_disabled = len(calls)
        mode = 10
        disabled = client.post("/api/handy/cloud/reconnect", json=binding)
        assert disabled.status_code == 409 and "заблокировал движение" in disabled.text
        assert not client.get("/api/handy").json()["ready"]
        assert all(method == "GET" for _, method, _ in calls[before_disabled:])
        mode = 7
        after = client.post("/api/handy/cloud/reconnect", json=binding).json()
        assert after["ready"] and after["device"]["id"] == two["id"]
        assert after["connection_id"] != before["connection_id"]
        assert after["max_bpm"] == 52 and after["stroke"] == {"lower": 20, "upper": 75}
        assert ("H02_pro", "GET", "/hsp/state") not in calls
        assert client.put("/api/handy", json={"device": one["id"], "stroke": one["stroke"]}).status_code == 409
        assert client.put("/api/handy", json={
            "device": two["id"], "connection": before["connection_id"], "stroke": two["stroke"],
        }).status_code == 409
        assert client.put("/api/handy", json={
            "device": two["id"], "connection": after["connection_id"], "stroke": two["stroke"],
        }).is_success
        mode = 10
        assert client.post("/api/handy/cloud/reconnect", json={
            "device": two["id"], "connection": after["connection_id"],
        }).status_code == 409
        info = next(row for row in client.get("/api/devices").json()["devices"] if row["id"] == two["id"])
        assert info["limit_bpm"] is None
        assert client.patch(device_url, json={"max_bpm": 120}).json()["max_bpm"] == 120
        assert client.request("DELETE", f"/api/devices/{two['id']}", json={}).is_success
        assert client.get("/api/handy").json()["stroke"] == default_stroke
        (remaining,) = client.get("/api/devices").json()["devices"]
        assert remaining["id"] == one["id"]


def test_pro_only_uses_measured_limits_with_factory_slider_settings():
    class ProCloud(MockCloud):
        def __init__(self):
            super().__init__()
            self.info = {"fw_version": "4.3.0", "hw_model_name": "H02_pro"}
            self.stroke_window = {"min": 0, "max": 1, "min_absolute": 5, "max_absolute": 119.326}
            self.configuration = {"x_max_speed": 450, "x_limit_start": 0,
                                  "x_limit_stop": 124.326, "overclock_enabled": False}

        async def request(self, method, path, body=None):
            if path == "/mode":
                return {"mode": 0}
            if path == "/hamp/state":
                return {"play_state": 0}
            if path == "/slider/state":
                return {"speed_absolute": 0.0, "position_absolute": 0, "position": -.044}
            if path == "/settings/slider":
                return self.configuration
            return await super().request(method, path, body)

    async def verify_profiles():
        remote = ProCloud()
        cloud = CloudHandy(client_factory=lambda _: remote)
        for accelerated in (False, True):
            remote.configuration["overclock_enabled"] = accelerated
            await cloud.configure(object())
            if accelerated:
                assert cloud.maximum_bpm == MAX_UNCALIBRATED_BPM
            else:
                assert cloud.maximum_bpm == HANDY_PRO_ENVELOPE.max_bpm
                assert cloud.reach(60/cloud.maximum_bpm) == 20

    asyncio.run(verify_profiles())
