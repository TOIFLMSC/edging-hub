import argparse
from ipaddress import ip_address
import json
import os
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import uvicorn

from .account_app import create_account_app
from .account_handy import read_handy_credential
from .accounts import Accounts
from .civet.winrt import BleakTransport


def running(url):
    try:
        with urlopen(url + "/api/health", timeout=0.5) as response:
            return json.load(response).get("service") == "edging_hub"
    except (URLError, ValueError, OSError, AttributeError):
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8764)
    parser.add_argument("--bind", type=ip_address, default="127.0.0.1")
    parser.add_argument("--trusted-proxy", type=ip_address, default="127.0.0.1")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=Path(os.getenv("LOCALAPPDATA") or Path.home()) / "EdgingHub")
    parser.add_argument("--handy-credential-file", type=Path)
    parser.add_argument("--public-origin", default=os.environ.get("EDGING_HUB_PUBLIC_ORIGIN"))
    maintenance = parser.add_mutually_exclusive_group()
    maintenance.add_argument("--prepare-accounts", action="store_true")
    maintenance.add_argument("--reset-admin-password", action="store_true")
    args = parser.parse_args()
    if args.prepare_accounts:
        Accounts.prepare(args.data_dir)
        return
    if args.reset_admin_password:
        accounts = Accounts(args.data_dir)
        accounts.reset("admin", offline=True)
        print(f"Одноразовый код сохранён в {accounts.setup_file}")
        return
    url = f"http://127.0.0.1:{args.port}"
    if running(url):
        if not args.no_browser:
            webbrowser.open(url)
        return

    def open_when_ready():
        for _ in range(50):
            if running(url):
                webbrowser.open(url)
                return
            time.sleep(0.1)

    civet = BleakTransport() if sys.platform == "win32" and not os.getenv("PULL_CD_REVISION") else None
    accounts = (Accounts(args.data_dir) if os.getenv("PULL_CD_REVISION") is not None
                else Accounts.prepare(args.data_dir))
    app = create_account_app(accounts, installation_key=read_handy_credential(args.handy_credential_file),
                             public_origin=args.public_origin, civet_transport=civet)
    if not args.no_browser:
        threading.Thread(target=open_when_ready, daemon=True).start()
    uvicorn.run(app, host=str(args.bind), port=args.port, forwarded_allow_ips=str(args.trusted_proxy))


if __name__ == "__main__":
    main()
