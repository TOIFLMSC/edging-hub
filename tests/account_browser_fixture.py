"""Managed profile with an in-process Handy Cloud transport for browser checks."""
from pathlib import Path
import sys

import uvicorn
from pydantic import SecretStr

from edging_hub.account_app import create_account_app
from edging_hub.accounts import Accounts
from edging_hub.handy_cloud import CloudHandy

from cloud_handy_fixture import MockCloud


class BrowserHandyCloud(MockCloud):
    def __init__(self, credentials):
        super().__init__()
        pro = credentials.connection_key.get_secret_value().endswith("-pro")
        self.info.update(hw_model_name="H02_pro" if pro else "H01", fw_version="4.4.0")
        self.stroke_window.update(min_absolute=5 if pro else 3, max_absolute=119.326 if pro else 107)

    async def request(self, method, path, body=None):
        if path == "/mode":
            return {"mode": 7}
        if path == "/slider/state":
            return {"position": .2, "position_absolute": 27.865, "speed_absolute": 0.}
        if path == "/settings/slider":
            return {"x_max_speed": 450, "x_limit_start": 0, "x_limit_stop": 124.326, "overclock_enabled": False}
        return await super().request(method, path, body)


if __name__ == "__main__":
    data, port = Path(sys.argv[1]), int(sys.argv[2])
    accounts = Accounts.prepare(data)
    app = create_account_app(accounts, installation_key=SecretStr("browser-fixture-application"),
                             cloud_factory=lambda: CloudHandy(client_factory=BrowserHandyCloud))
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
