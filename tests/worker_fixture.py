"""Local-only devices. No external calls or physical devices in Chrome tests."""
import asyncio
from pathlib import Path
import sys

from pydantic import SecretStr
import uvicorn

from edging_hub import browser_run
from edging_hub.account_handy import AccountHandy
from edging_hub.accounts import Accounts
from edging_hub.app import create_app
from edging_hub.civet.browser import BrowserTransport
from edging_hub.handy_cloud import CloudHandy
from edging_hub.presets import Preset
from edging_hub.store import Store
from tests.cloud_handy_fixture import MockCloud


class Pro(MockCloud):
    def __init__(self):
        super().__init__()
        self.info = {'fw_version': '4.3.0', 'hw_model_name': 'H02_pro'}
        self.stroke_window |= {'min_absolute': 5, 'max_absolute': 119.326}

    async def request(self, method, path, body=None):
        if path == '/mode':
            return {'mode': 4}
        if path == '/settings/slider':
            return {'x_max_speed': 450, 'x_limit_start': 0, 'x_limit_stop': 124.326, 'overclock_enabled': False}
        return await super().request(method, path, body)


def build(root):
    path = root / 'hub.sqlite3'
    (root / 'browser-cloud.json').write_text('{}')
    accounts = Accounts.prepare(root / 'users')
    owner = accounts.user('admin')
    accounts.add_device(owner.id, 'fixture-device', 'H02_pro', select=True)
    keys = AccountHandy(accounts, SecretStr('fixture-application')).for_account(owner.id)
    remote = Pro()
    cloud = CloudHandy(client_factory=lambda _: remote)
    asyncio.run(keys.configure(cloud))
    Store(path).save(Preset(name='Worker Test', warmup_enabled=False))
    app = create_app(path, civet_transport=BrowserTransport(), handy_cloud=cloud, handy_keys=keys)
    remote.expose_state(app)
    return app


if __name__ == '__main__':
    browser_run.client_token = lambda *_: 'fixture-token'
    uvicorn.run(build(Path(sys.argv[1])), host='127.0.0.1', port=int(sys.argv[2]))
