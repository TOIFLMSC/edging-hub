import json
from contextlib import closing
from unittest.mock import patch

from fastapi.testclient import TestClient

from edging_hub.app import create_app
from edging_hub.civet.recordings import decode_recording
from edging_hub.civet.transport import SimulatedTransport
from edging_hub.live import GAME_UI_PROTOCOL
from edging_hub.presets import Settings, SettingsInput
from edging_hub.store import Store


def test_live_service_recording_stops_only_for_owner_and_survives_restart(tmp_path):
    url = 'http://127.0.0.1:8764'
    path = tmp_path / 'hub.sqlite3'
    transport = SimulatedTransport()
    with TestClient(create_app(path, civet_transport=transport), base_url=url) as client:
        generator = client.get('/api/defaults').json()
        generator['warmup_enabled'] = False
        preset = client.post('/api/presets', json=generator).json()['id']
        found = client.post('/api/civet/scan', json={}).json()['devices']
        client.post('/api/civet/connect', json={'device_id': found[0]['id']}).raise_for_status()
        headers = {'Origin': url}
        socket = 'ws://127.0.0.1:8764/api/live/ws'
        with client.websocket_connect(socket, headers=headers) as owner, client.websocket_connect(
            socket, headers=headers,
        ) as viewer:
            owner_ticket = owner.receive_json()['ticket']
            viewer_ticket = viewer.receive_json()['ticket']
            play = {'ticket': owner_ticket, 'action': 'play', 'preset': preset,
                    'ui_protocol': GAME_UI_PROTOCOL, 'command_id': 'start', 'civet_mode': 'service'}
            game = client.post('/api/live', json=play).json()['id']

            marker = {"ticket": owner_ticket, "game": game, "kind": "motion_stop",
                      "input_clock": {"at": 1.25, "uncertainty_ms": 30}}
            endpoint = "/api/civet/calibration/marker"
            assert client.post(endpoint, json=marker | {"ticket": viewer_ticket}).status_code == 403
            assert client.post(endpoint, json=marker | {"game": "different"}).status_code == 409
            client.post(endpoint, json=marker).raise_for_status()
            log = client.app.state.live.civet.log
            with patch.object(log, 'append', return_value=False):
                assert client.post(endpoint, json=marker).status_code == 503

            async def pressure_and_disconnect():
                transport.connection.notify(bytes.fromhex('d001000000000000e7ff00000000000000'))
                transport.connection.drop()

            client.portal.call(pressure_and_disconnect)
            command = {'ticket': owner_ticket, 'action': 'E', 'game': game,
                       'command_id': 'manual-edge', 'input_clock': {'at': 1, 'uncertainty_ms': 1}}
            client.post('/api/live', json=command).raise_for_status()
            client.post('/api/live', json=command).raise_for_status()
            finish = command | {'action': 'stop_session', 'command_id': 'stop'}
            assert client.post('/api/live', json=finish | {'ticket': viewer_ticket}).status_code == 403
            response = client.post('/api/live', json=finish)
            assert response.json()['reason'] == 'player_stopped'
        assert client.post('/api/live', json=finish).status_code == 403
    with TestClient(create_app(path, civet_transport=transport), base_url=url) as client:
        log_url = f'/api/civet/recordings/{game}'
        result = client.get(f'/api/history/{game}').json()
        assert result['journal'][-1]['kind'] == 'finished'
        meta, events = decode_recording(client.get(log_url + '/export').text)
        assert meta['game_id'] == game and meta['mode'] == 'service' and meta['status'] == 'complete'
        assert any(row.get('pressure_kpa') == -0.25 for row in events)
        controls = [row for row in events if row['kind'] == 'motion_marker']
        assert len(controls) == 1 and controls[0]['class'] == 'motion_stop'
        assert controls[0]['input_clock'] == marker['input_clock']
        manual = [row for row in events if row['kind'] == 'manual']
        assert len(manual) == 1 and manual[0]['action'] == 'E' and manual[0]['accepted']
        assert manual[0]['quality'] == 'disconnected'
        assert manual[0]['input_clock'] == {'at': 1, 'uncertainty_ms': 1}
        assert manual[0]['server_received_ns'] <= manual[0]['received_ns']
        episodes = client.get(log_url + '/episodes').json()
        episode = next(item['id'] for item in episodes if item['event'] == 'edge')
        target = log_url + '/episodes/' + episode
        assert client.post(target, json={'outcome': 'ruin', 'onset_seconds': 1000}).status_code == 409
        assert client.post(target, json={'outcome': 'ruin', 'onset_seconds': 0}).status_code == 200
        assert client.get(f'/api/history/{game}').json()['counts'] == result['counts']
        annotation = decode_recording(client.get(log_url + '/export').text)[1][-1]
        assert annotation['outcome'] == 'ruin' and annotation['onset_received_ns'] == meta['started_ns']
        assert client.request('DELETE', log_url, json={}).status_code == 200
        assert client.get(log_url).status_code == 404


def test_saving_audio_without_civet_keeps_settings_compatible_with_older_builds(tmp_path):
    store = Store(tmp_path / 'hub.sqlite3')
    store.settings(Settings(civet_recording=False))
    store.settings(SettingsInput(metronome_volume=40))
    assert not Store(store.path).settings().civet_recording
    with closing(store.connect()) as db:
        settings = json.loads(db.execute('SELECT data FROM settings WHERE id=1').fetchone()[0])
    assert settings['metronome_volume'] == 40
    assert 'civet_recording' not in settings
    with closing(store.connect()) as db, db:
        db.execute('DELETE FROM civet_preferences')
        db.execute("UPDATE settings SET data=json_set(data, '$.civet_recording', json('false')) WHERE id=1")
    assert not Store(store.path).settings().civet_recording
    with closing(store.connect()) as db:
        settings = json.loads(db.execute('SELECT data FROM settings WHERE id=1').fetchone()[0])
    assert 'civet_recording' not in settings


def test_recording_preference_persists_across_restart(tmp_path):
    path = tmp_path / 'hub.sqlite3'
    url = 'http://127.0.0.1:8764'
    for enabled in (None, False):
        with TestClient(create_app(path, civet_transport=SimulatedTransport()), base_url=url) as client:
            assert client.get('/api/civet').json()['recording_enabled'] is (enabled is None)
            if enabled is None:
                response = client.put('/api/civet/recording', json={'enabled': False})
                assert response.json()['recording_enabled'] is False
            assert 'civet_recording' not in client.get('/api/settings').json()


def test_late_battle_connection_and_immediate_opt_out(tmp_path):
    path = tmp_path / 'hub.sqlite3'
    url = 'http://127.0.0.1:8764'
    transport = SimulatedTransport()
    with TestClient(create_app(path, civet_transport=transport), base_url=url) as client:
        generator = client.get('/api/defaults').json()
        generator['warmup_enabled'] = False
        preset = client.post('/api/presets', json=generator).json()['id']
        with client.websocket_connect('ws://127.0.0.1:8764/api/live/ws', headers={'Origin': url}) as owner:
            ticket = owner.receive_json()['ticket']
            game = client.post('/api/live', json={'ticket': ticket, 'action': 'play', 'command_id': 'start',
                                                   'preset': preset}).json()['id']
            common = {'ticket': ticket, 'game': game}
            client.post('/api/live', json=common | {'command_id': 'e', 'action': 'E'}).raise_for_status()
            devices = client.post('/api/civet/scan', json={'ticket': ticket}).json()['devices']
            client.post('/api/civet/connect', json={'ticket': ticket, 'device_id': devices[0]['id']}).raise_for_status()

            async def emit(pressure):
                transport.connection.notify(bytes.fromhex(f'd001000000000000{pressure}00000000000000'))

            client.portal.call(emit, '1603')
            assert client.get('/api/civet').json()['recording'] == game
            off = client.put('/api/civet/recording', json={'ticket': ticket, 'enabled': False}).json()
            assert off['recording'] is None and not off['recording_enabled']
            client.portal.call(emit, 'a806')
            assert client.get('/api/civet').json()['sample']['pressure_kpa'] == 17.04
            client.put('/api/civet/recording', json={'ticket': ticket, 'enabled': True}).raise_for_status()
            client.portal.call(emit, 'e7ff')
            client.post('/api/live', json=common | {'command_id': 'stop', 'action': 'stop_session'}).raise_for_status()
        log = f'/api/civet/recordings/{game}'
        meta, rows = decode_recording(client.get(log + '/export').text)
        assert meta['mode'] == 'battle' and meta['status'] == 'incomplete'
        assert [(row['reason']) for row in rows if row['kind'] == 'gap'] == ['awaiting_sensor', 'recording_disabled']
        assert [row['pressure_kpa'] for row in rows if row['kind'] == 'pressure'] == [7.9, -0.25]
        mark = next(row for row in rows if row['kind'] == 'manual')
        assert mark['action'] == 'E' and mark['accepted'] and mark['quality'] == 'disconnected'
        episode = client.get(log + '/episodes').json()[0]['id']
        assert client.post(log + '/episodes/' + episode, json={'outcome': 'full', 'onset_seconds': 0}).status_code == 200
