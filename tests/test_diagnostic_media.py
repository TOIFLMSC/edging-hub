"""Test the real player routes against an in-process channel, including a cold account restore."""
from contextlib import closing

from fastapi.testclient import TestClient

from edging_hub import diagnostic_lab as lab, diagnostic_lab_media as media
from edging_hub.account_handy import AccountHandy
from edging_hub.accounts import Accounts
from edging_hub.app import create_app
from edging_hub.handy_cloud import CloudHandy
from edging_hub.live import GAME_UI_PROTOCOL
from edging_hub.store import Store
from telegram_fixture import FakeTelegram, PEER as FIXTURE

PEER = '-1000000000111'


def test_player_is_bound_to_the_test_channel_and_disposable(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, 'preview_enabled', lambda *_: True)
    monkeypatch.setattr(lab, 'diagnostic_channel', lambda *_: PEER)
    monkeypatch.setattr(media, 'diagnostic_channel', lambda *_: PEER)
    adapter = media.DiagnosticTelegram
    monkeypatch.setattr(media, 'DiagnosticTelegram', None)
    (tmp_path / 'browser-cloud.json').write_text('{}')
    accounts = Accounts.prepare(tmp_path)
    owner, _ = accounts.activate('admin', accounts.setup_file.read_text().strip(), 'synthetic login only')
    telegram = FakeTelegram()
    telegram.reads[PEER] = telegram.reads.pop(FIXTURE)
    telegram.data[PEER] = telegram.data.pop(FIXTURE)
    keys = AccountHandy(accounts, None).for_account(owner.id)
    path = tmp_path / 'hub.sqlite3'
    app = create_app(path, handy_keys=keys, handy_cloud=CloudHandy(), telegram=telegram)

    async def authenticated(scope, receive, send):
        await app(dict(scope, auth_active=lambda: True), receive, send)

    with TestClient(authenticated, base_url='http://localhost', headers={'Origin': 'http://localhost'}) as client:
        assert not client.get('/api/diagnostic').json()['media']
        monkeypatch.setattr(media, 'DiagnosticTelegram', adapter)
        original_owner, telegram.owner = telegram.owner, None

        async def restore():
            telegram.owner = original_owner
            return telegram.owner

        monkeypatch.setattr(telegram, 'account', restore)
        assert client.get('/api/diagnostic').json()['media']
        ticket = app.state.live.connect(lambda: True)
        permit = client.post('/api/diagnostic/permit', json=dict(ticket=ticket, scenario='history', ttl=60,
                                                                 handy=False, civet=False)).json()
        headers = {lab.HEADER: permit['permit']}
        spec = client.post('/api/browser/start', headers=headers, json=dict(
            ticket=ticket, command_id='start', action='play', preset='diagnostic', ui_protocol=GAME_UI_PROTOCOL)).json()
        assert PEER not in str(spec)
        player = {'X-Controller': ticket, 'X-Session': spec['game']}

        def post(path, **data):
            return client.post('/api/telegram/' + path, headers=player, json=data)

        assert client.post('/api/telegram/next', json={}).status_code == 403
        assert post('prepare/ordinary').status_code == post('repost').status_code == 403
        for _ in range(6):
            response = post('next')
            if response.status_code != 202:
                break
        assert response.status_code == 200
        player['X-Offer'] = response.headers['X-Offer']
        assert post('shown').status_code == 409
        assert post('ready').status_code == 204
        assert post('shown').headers['X-History-Count'] == '1'
        assert post('release').status_code == 204
        assert post('replay/0').status_code == 200
        update = dict(ticket=ticket, game=spec['game'], access=spec['access'], seq=1, rows=[], events=[], abandon=True)
        assert client.post('/api/browser/sync', headers=headers, json=update).json()['closed']
        assert post('next').status_code in (403, 409)
        assert telegram.calls and all(action == 'download' and peer == PEER for action, peer, _ in telegram.calls)
        with closing(Store(path).connect()) as db:
            for table in ('games', 'game_events', 'browser_game', 'shown_media', 'pending_reads', 'media_plans'):
                assert not db.execute(f'SELECT 1 FROM {table}').fetchone()
