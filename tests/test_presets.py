from fastapi.testclient import TestClient
from contextlib import closing
import random
import pytest
from starlette.websockets import WebSocketDisconnect

from edging_hub.app import create_app
from edging_hub.duration import estimate_duration
from edging_hub.presets import Preset
from edging_hub.session import Session
from edging_hub.store import Store
from test_session import play_out


def client(path):
    return TestClient(create_app(path), base_url="http://127.0.0.1:8764")


def test_history_exposes_only_finished_games_and_keeps_snapshot(tmp_path):
    path = tmp_path / "history.db"
    store = Store(path)
    preset = Preset(name="Два Ruin", duration=(1, 1))
    key = store.save(preset)["id"]
    game = Session.start_saved(store, key, random.Random(0))
    preset.name = "Другое имя"
    store.save(preset, key, 1)
    with client(path) as api:
        assert api.get("/api/history").json() == []
        assert api.get(f"/api/history/{game.id}").status_code == 404
        play_out(game, 5000)
    with client(path) as api:
        history = api.get("/api/history").json()
        assert [(row["id"], row["preset"]) for row in history] == [(game.id, "Два Ruin")]
        result = api.get(f"/api/history/{game.id}").json()
        assert result["reason"] == "completed" and result["journal"][-1]["kind"] == "finished"


def test_reopen_two_presets(tmp_path):
    db = tmp_path / "presets.db"
    with client(db) as api:
        preset = api.get("/api/defaults").json()
        first = api.post("/api/presets", json=preset).json()
        preset.update(name="Второй", duration=[2, 2])
        second = api.post("/api/presets", json=preset).json()
        preset.update(name="После правки")
        response = api.put(f"/api/presets/{second['id']}", json=preset,
                           headers={"If-Match": "1"})
        assert response.json()["revision"] == 2
        assert api.put(f"/api/presets/{second['id']}", json=preset,
                       headers={"If-Match": "1"}).status_code == 409
        assert api.put(f"/api/presets/{second['id']}", json=preset,
                       headers={"If-Match": str(2**63)}).status_code == 422
    with client(db) as api:
        items = {p["id"]: p for p in api.get("/api/presets").json()}
        assert items[first["id"]]["name"] == first["name"]
        assert items[second["id"]]["name"] == "После правки"
        assert items[second["id"]]["duration"] == [2, 2]


def test_launch_estimate_includes_final_phase_without_creating_a_game(tmp_path):
    db = tmp_path / "estimate.db"
    with client(db) as api:
        preset = Preset(duration=(1, 1), warmup_enabled=False, patterns={"steady"},
                        edge={"enabled": False, "countdown": (5, 5), "phase": (10, 10)},
                        ruin={"enabled": False}, full={"count": (1, 1)},
                        final={"full": 100, "ruin": 0, "denial": 0})
        saved = api.post("/api/presets", json=preset.model_dump(mode="json")).json()
        path = f"/api/presets/{saved['id']}/duration-estimate"
        response = api.get(path)
        assert response.status_code == 200
        # 60 s nominal + 5 s preparation + 10 s confirmation + 10 s hold
        # + 10 s Full confirmation + 16 s cooldown.
        assert response.json() == {"low_seconds": 111, "high_seconds": 111}
        assert api.get(path).json() == response.json()
        assert api.get("/api/history").json() == []
        assert api.get("/api/presets/absent/duration-estimate").status_code == 404
    with closing(Store(db).connect()) as connection:
        assert connection.execute("SELECT count(*) FROM games").fetchone() == (0,)


def test_hidden_counts_are_taken_from_the_saved_session_snapshot(tmp_path):
    db = Store(tmp_path / "hide-counts.db")
    original = Preset()
    assert not original.hide_event_counts
    original.hide_event_counts = True
    saved = db.save(original)
    game = Session.start_saved(db, saved["id"], random.Random(1))
    original.hide_event_counts = False
    db.save(original, saved["id"], saved["revision"])
    assert game.public_state()["hide_event_counts"]
    assert game.public_state()["counts"] == {"edge": 0, "ruin": 0, "full": 0}


def test_estimate_budget_fallback_includes_mandatory_edge_gaps():
    preset = Preset(duration=(1, 1), interval=(1, 1), warmup_enabled=False, patterns={"steady"},
                    edge={"count": (2, 2), "gap": (3600, 3600), "rest": (0, 0),
                          "countdown": (0, 0), "phase": (0, 0)},
                    ruin={"enabled": False}, full={"count": (1, 1)},
                    final={"full": 100, "ruin": 0, "denial": 0})
    low, high = estimate_duration(preset.model_dump_json(), 120)
    assert low == 7200 + 3 * 10 + 10 + 16
    assert high is None


def test_estimate_budget_fallback_includes_each_mandatory_task_interval():
    preset = Preset(duration=(1, 1), interval=(3600, 3600), warmup_enabled=False, patterns={"steady"},
                    edge={"count": (999, 999), "gap": (0, 0), "rest": (0, 0),
                          "countdown": (0, 0), "phase": (0, 0)},
                    ruin={"enabled": False}, full={"count": (1, 1)},
                    final={"full": 100, "ruin": 0, "denial": 0})
    low, high = estimate_duration(preset.model_dump_json(), 120)
    assert low == 999 * 3600 + 1000 * 10 + 10 + 16
    assert high is None


def test_estimate_respects_first_beat_alignment_at_nominal_end():
    preset = Preset(duration=(1, 1), interval=(1, 1), warmup_enabled=False, patterns={"cluster"},
                    standard_bpm=(30, 30), tempo_percent=100,
                    stroking={"cluster_sets": (1, 1), "cluster_reps": (43, 43)},
                    edge={"enabled": False, "countdown": (0, 0), "phase": (0, 0)},
                    ruin={"enabled": False}, full={"count": (1, 1)},
                    final={"full": 100, "ruin": 0, "denial": 0})
    assert estimate_duration(preset.model_dump_json(), 45) == (96, 96)


def test_estimate_advances_across_fractional_cluster_deadlines():
    preset = Preset(duration=(1, 2), warmup_enabled=False, interval=(1, 23), patterns={"cluster"},
                    edge={"countdown": (2, 80), "phase": (1, 50)}, standard_bpm=(4, 80),
                    stroking={"cluster_reps": (2, 32), "cluster_sets": (1, 3)})
    sample = Session.duration_sample(preset, random.Random(1), 67)
    assert sample == pytest.approx(466.787, abs=.001)
    low, high = estimate_duration(preset.model_dump_json(), 67)
    assert low <= sample <= high


@pytest.mark.parametrize("changes", [
    {"name": " "}, {"duration": [5, 2]}, {"final": {"full": 60, "ruin": 20, "denial": 0}},
])
def test_invalid_presets(tmp_path, changes):
    with client(tmp_path / "test.db") as api:
        data = api.get("/api/defaults").json()
        assert api.post("/api/presets", json=data | changes).status_code == 422


def test_disabled_type_keeps_bounds_and_checks_origin(tmp_path):
    with client(tmp_path / "test.db") as api:
        data = api.get("/api/defaults").json()
        data["ruin"].update(enabled=False, count=[1, 2])
        data["final"].update(ruin=0, full=100)
        assert api.post("/api/presets", json=data).json()["ruin"]["count"] == [1, 2]
        assert api.post("/api/presets", json=data, headers={"Origin": "http://other.local"}).status_code == 403


def test_local_settings_after_restart(tmp_path):
    path = tmp_path / "settings.db"
    with client(path) as api:
        assert api.get("/api/settings").json()["metronome_volume"] == 65
        assert api.get("/api/settings").json()["media_volume"] == 70
        assert api.put("/api/settings", json={"max_bpm": 240}).status_code == 200
        assert api.put("/api/settings", json={"media_cache_mib": 100}).status_code == 200
        assert api.put("/api/settings", json={"media_file_limit_mib": 180}).status_code == 200
        assert api.put("/api/settings", json={"metronome_volume": 0}).status_code == 200
        assert api.put("/api/settings", json={"media_volume": 81}).status_code == 200
        assert api.put("/api/settings", json={"media_volume": 101}).status_code == 422
        assert api.put("/api/settings", json={"max_bpm": 0}).status_code == 422
        assert api.get("/api/settings", headers={"Host": "outside.invalid"}).status_code == 400
    with client(path) as api:
        assert api.get("/api/settings").json() == {"max_bpm": 240, "media_cache_mib": 100,
                                                  "media_file_limit_mib": 180, "telegram_repost": None,
                                                  "metronome_volume": 0, "media_volume": 81}
        with api.websocket_connect("ws://127.0.0.1:8764/api/live/ws", headers={"Origin": "http://127.0.0.1:8764"}) as ws:
            frame = ws.receive_json()
            assert frame["volume"] == 0 and frame["media_volume"] == 81


def test_audio_settings_ignore_older_requests_from_the_same_slider(tmp_path):
    with client(tmp_path / "settings.db") as api:
        source = "832baab4-037c-47dc-b562-6d8f4ad45715"

        def change(field, value, sequence):
            response = api.put("/api/settings/audio", json={
                "source": source, "sequence": sequence, "field": field, "value": value,
            })
            assert response.status_code == 200
            return response.json()

        assert change("metronome_volume", 33, 3)["metronome_volume"] == 33
        assert change("media_volume", 21, 2)["media_volume"] == 21
        assert change("metronome_volume", 30, 1)["metronome_volume"] == 33
        settings = api.get("/api/settings").json()
        assert settings["metronome_volume"] == 33 and settings["media_volume"] == 21


def test_media_durations_persist_with_preset(tmp_path):
    path = tmp_path / 'durations.db'
    with client(path) as api:
        data = api.get('/api/defaults').json()
        assert data['media']['photo_seconds'] == 5
        assert data['media']['gif_min_seconds'] == 10
        assert data['media']['video_mode'] == 'full'
        data['media'].update(photo_seconds=8, gif_mode='fixed', gif_seconds=6, video_mode='limited', video_seconds=15)
        assert api.post('/api/presets', json=data).status_code == 201
    with client(path) as api:
        stored = api.get('/api/presets').json()[0]['media']
        assert stored | {'formats': sorted(stored['formats'])} == data['media'] | {'formats': sorted(data['media']['formats'])}


def test_final_requires_available_event(tmp_path):
    with client(tmp_path / "final.db") as api:
        data = api.get("/api/defaults").json()
        data["ruin"]["count"] = [0, 0]
        assert api.post("/api/presets", json=data).status_code == 422
        data["denial_enabled"] = True
        data["final"] = {"ruin": 0, "full": 0, "denial": 100}
        assert api.post("/api/presets", json=data).status_code == 201


def test_websocket_rejects_foreign_origin_before_routing(tmp_path):
    with client(tmp_path / "local.db") as api:
        with pytest.raises(WebSocketDisconnect) as rejected:
            with api.websocket_connect("ws://127.0.0.1:8764/session",
                                       headers={"Origin": "http://other.local"}):
                pytest.fail("Unexpected connection")
        assert rejected.value.code == 1008
