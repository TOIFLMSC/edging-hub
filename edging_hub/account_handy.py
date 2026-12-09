"""Keep Handy's installation credential separate from per-account connection keys."""

import asyncio
import json
import os
import sqlite3
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .handy_cloud import CloudCredentials, HandyCloudError
from .handy import StrokeRange
from .presets import Bpm


class ConnectionKey(BaseModel):
    model_config = ConfigDict(extra="forbid")
    connection_key: SecretStr


class DeviceEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stroke: StrokeRange | None = None
    max_bpm: Bpm | None = None
    label: str | None = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def has_changes(self):
        if self.stroke is None and self.max_bpm is None and self.label is None:
            raise ValueError("Укажите название, ход или максимальный BPM")
        if self.label is not None:
            self.label = self.label.strip()
        return self


def read_handy_credential(path: Path | None = None) -> SecretStr | None:
    if path is None:
        directory = os.getenv("CREDENTIALS_DIRECTORY")
        path = Path(directory) / "handy_api" if directory else None
        if path is None or not path.exists():
            return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or len(data) != 1:
            raise ValueError
        if isinstance(value := data.get("application_id"), str):
            value = value.strip()
            if value.startswith("Bearer "):
                raise ValueError
        elif isinstance(value := data.get("bearer_token"), str):
            value = "Bearer " + value.strip().removeprefix("Bearer ")
            if not value.removeprefix("Bearer "):
                raise ValueError
        else:
            raise ValueError
        return CloudCredentials(connection_key=SecretStr("validation"), api_key=SecretStr(value)).api_key
    except (ValueError, OSError, TypeError):
        raise ValueError("Файл ключа приложения Handy недоступен или имеет неверный формат") from None


class AccountHandy:
    def __init__(self, accounts, installation_key):
        self.accounts = accounts
        self.installation_key = installation_key
        self.lock = asyncio.Lock()

    def for_account(self, account_id):
        return AccountHandyKey(self, account_id)


class AccountHandyKey:
    def __init__(self, installation, account_id):
        self.installation = installation
        self.account_id = account_id

    def status(self):
        return {"managed_credentials": True,
                "application_configured": self.installation.installation_key is not None,
                "saved_connection_key": self.installation.accounts.handy_key(self.account_id) is not None}

    @property
    def accounts(self):
        return self.installation.accounts

    def selected(self):
        return next((item for item in self.accounts.devices(self.account_id) if item.selected), None)

    def credentials(self, connection_key):
        common = self.installation.installation_key
        if common is None:
            raise HandyCloudError("Ключ приложения Handy не настроен на сервере")
        try:
            credentials = CloudCredentials(connection_key=connection_key, api_key=common)
        except ValueError:
            raise HandyCloudError("Проверьте ключ подключения Handy") from None
        key = credentials.connection_key.get_secret_value()
        if self.accounts.handy_owner(key) not in {None, self.account_id}:
            raise HandyCloudError("Это устройство уже закреплено за другой учётной записью")
        return credentials, key

    async def pair(self, cloud, connection_key, settings):
        async with self.installation.lock:
            credentials, key = self.credentials(connection_key)
            _, model = await cloud.device_info(cloud.client_factory(credentials))
            return self.accounts.add_device(self.account_id, key, model, settings=settings)

    async def configure(self, cloud, *, still_requested=lambda: True):
        async with self.installation.lock:
            if not still_requested():
                raise HandyCloudError('Переподключение отменено')
            devices = self.accounts.devices(self.account_id)
            device = next((item for item in devices if item.selected), None)
            if device is None:
                raise HandyCloudError("Сначала выберите устройство для игры")
            connection_key = SecretStr(self.accounts.device_key(self.account_id, device.id))
            credentials, key = self.credentials(connection_key)
            if device.stop_pending and cloud.device_id != device.id:
                await cloud.verify_saved_stop(credentials, device.id)
            elif any(item.stop_pending for item in devices):
                await cloud.wait_for_saved_motion_window()
            if not still_requested():
                raise HandyCloudError('Переподключение отменено')
            await cloud.configure(credentials, stroke=device.stroke)
            try:
                _, model = cloud.device_version
                saved = self.accounts.add_device(self.account_id, key, model)
            except sqlite3.Error:
                # A connected handle must not survive a failure to record its exclusive owner.
                cloud.connection_id = None
                raise
            cloud.device_id, cloud.user_max_bpm = saved.id, saved.max_bpm
            cloud.set_stroke(saved.stroke)

    def mark_motion(self, device_id, pending):
        try:
            self.accounts.device_motion(self.account_id, device_id, pending)
        except sqlite3.Error:
            raise HandyCloudError("Не удалось сохранить состояние остановки Handy") from None
