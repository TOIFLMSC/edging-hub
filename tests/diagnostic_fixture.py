"""Synthetic managed account, no live telemetry, network dependencies or equipment."""
from contextlib import closing
import json
from pathlib import Path
import sys
from threading import Thread

from pydantic import SecretStr
import uvicorn

from edging_hub import account_app, browser_run, diagnostic_lab, diagnostic_lab_media
from edging_hub.handy_cloud import CloudHandy
from edging_hub.presets import Preset
from edging_hub.accounts import Accounts
from edging_hub.store import Store
from edging_hub.telegram import Media
from tests.telegram_fixture import FakeTelegram
from tests.worker_fixture import Pro


CHANNEL = '-1000000000111'


class LabTelegram(FakeTelegram):
    def __init__(self):
        super().__init__()
        size = len(self.picture())
        self.data[CHANNEL] = [
            Media(i, None, 'photo', 0, 'image/jpeg', size=size, identity=i)
            for i in range(1, 13)
        ]

    async def messages(self, peer, after, *, expected_account):
        self.record('messages', peer, after)
        async for item in super().messages(peer, after, expected_account=expected_account):
            yield item

    async def attachment(self, peer, message, *, expected_account):
        self.record('attachment', peer, message)
        return await super().attachment(peer, message, expected_account=expected_account)


if __name__ == '__main__':
    root, port = Path(sys.argv[1]), int(sys.argv[2])
    Store(root / 'hub.sqlite3')
    accounts = Accounts.prepare(root)
    owner, _ = accounts.activate('admin', accounts.setup_file.read_text().strip(), 'synthetic diagnostic login')
    (root / 'browser-cloud.json').write_text('{}')
    diagnostic_lab.preview_enabled = lambda *_: True
    diagnostic_lab.diagnostic_channel = diagnostic_lab_media.diagnostic_channel = lambda *_: CHANNEL
    telegram = LabTelegram()
    account_app.Telegram = lambda *args, **kwargs: telegram
    Store(accounts.profile_path(owner) / 'hub.sqlite3').save(Preset(name='Lab Preview'))
    accounts.add_device(owner.id, 'fixture-device', 'H02_pro', select=True)
    browser_run.client_token = lambda *_: 'fixture-token'
    app = account_app.create_account_app(accounts, installation_key=SecretStr('fixture-application'),
                                         cloud_factory=lambda: CloudHandy(client_factory=lambda _: Pro()))

    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning'))

    def shutdown_on_eof():
        sys.stdin.buffer.read()
        server.should_exit = True

    Thread(target=shutdown_on_eof, daemon=True).start()
    server.run()
    store = Store(accounts.profile_path(owner) / 'hub.sqlite3')
    tables = ('games', 'game_events', 'game_commands', 'browser_game', 'shown_media',
              'shown_origins', 'pending_reads', 'media_plans')
    with closing(store.connect()) as db:
        rows = {table: db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0] for table in tables}
    (root / 'isolation.json').write_text(json.dumps(dict(rows=rows, calls=telegram.calls, channel=CHANNEL)))
