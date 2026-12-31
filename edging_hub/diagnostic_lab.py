"""Stage-only, single-use authorization for browser diagnostics."""
from contextlib import closing
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
from typing import Literal, get_args

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, StrictBool

from .presets import Model

HEADER = "X-Diagnostic-Lab"
Scenario = Literal["smoke", "pause", "media", "tempo", "history"]
MEDIA_SCENARIOS = {"media", "history"}
MAX_TTL = 90
PERMIT_SECONDS = 20
LEASE_SECONDS = 4


def _config(public_origin, root):
    if not public_origin or not public_origin.startswith("https://"):
        return {}
    if not os.getenv("PULL_CD_REVISION") or not Path("/opt/preview/adapter.py").is_file():
        return {}
    try:
        data = json.loads((root / "diagnostics.json").read_bytes())
    except (OSError, ValueError):
        return {}
    if isinstance(data, dict) and data.get("origin") == public_origin:
        return data
    return {}


def preview_enabled(public_origin, root):
    return bool(_config(public_origin, root))


def diagnostic_channel(public_origin, root):
    peer = _config(public_origin, root).get("channel")
    if isinstance(peer, str) and re.fullmatch(r"-100[0-9]{1,15}", peer):
        return peer
    return None


def can_diagnose(request, keys, public_origin, root):
    check = request.scope.get("auth_active")
    return bool(preview_enabled(public_origin, root) and keys and check and check()
                and any(user.id == keys.account_id and user.owner and user.enabled and user.activated
                        for user in keys.accounts.users()))


def _authorize(request, keys, public_origin, root):
    if not preview_enabled(public_origin, root):
        raise HTTPException(404, "Диагностика недоступна")
    if not can_diagnose(request, keys, public_origin, root):
        raise HTTPException(403, "Нужна активная учётная запись администратора")


def unfinished(live):
    # A crashed server-side game may still have no final reason after a restart.
    try:
        with closing(live.store.connect()) as db:
            return db.execute("SELECT 1 FROM games WHERE reason IS NULL LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        return True


def _busy(live, connecting):
    return (not live.browser_available or live.active() or connecting.locked()
            or getattr(live, "diagnostic_busy", lambda: True)()
            or getattr(live, "diagnostic_locked", lambda: True)() or unfinished(live))


def _peer(live, public_origin, root):
    peer = diagnostic_channel(public_origin, root)
    if peer and getattr(live, "diagnostic_media_available", lambda _: False)(peer):
        return peer
    return None


def ticket_active(live, ticket):
    check = live.owner_checks.get(ticket)
    return ticket in live.tickets and check and check()


class PermitInput(Model):
    ticket: str = Field(min_length=1, max_length=100)
    scenario: Scenario
    handy: StrictBool
    civet: StrictBool
    ttl: int = Field(strict=True, ge=5, le=MAX_TTL)


def _bindings(live, body):
    motor = sensor = None
    if body.handy:
        cloud = live.handy_cloud
        if not cloud or not cloud.device_id or not cloud.connection_id:
            raise HTTPException(409, "Подключите Handy перед диагностикой")
        motor = (cloud.device_id, cloud.connection_id, cloud.stroke.lower, cloud.stroke.upper)
    if body.civet:
        link = live.browser_civet_link(body.ticket)
        if not link:
            raise HTTPException(409, "Нет свежего потока Civet")
        sensor = link[0].binding(link[1])
    return motor, sensor


@dataclass(frozen=True)
class Permit:
    value: str
    body: PermitInput
    expires: float
    peer: str | None
    account: str | None
    bindings: tuple

    def matches(self, value):
        return value.isascii() and secrets.compare_digest(self.value, value)

    def validate(self, live, cmd, public_origin, root):
        if time.monotonic() >= self.expires or not ticket_active(live, self.body.ticket):
            raise HTTPException(403, "Срок разрешения истёк или вкладка закрыта")
        if (cmd.ticket != self.body.ticket or cmd.handy != self.body.handy
                or bool(cmd.civet_browser_link) != self.body.civet or cmd.civet_mode != "battle"
                or cmd.preset != "diagnostic"):
            raise HTTPException(403, "Запуск не соответствует разрешению")
        if self.bindings != _bindings(live, self.body):
            raise HTTPException(409, "Подключение или диапазон изменились. Подготовьте запуск заново")
        if self.peer and (_peer(live, public_origin, root) != self.peer
                          or live.diagnostic_account() != self.account):
            raise HTTPException(409, "Тестовый канал недоступен")


def consume(request, live, cmd, keys, connecting, public_origin, root):
    _authorize(request, keys, public_origin, root)
    permit = getattr(live, "diagnostic_permit", None)
    if not permit or not permit.matches(request.headers[HEADER]):
        raise HTTPException(403, "Запросите новое разрешение")
    live.diagnostic_permit = None
    if _busy(live, connecting):
        raise HTTPException(409, "Стенд занят")
    permit.validate(live, cmd, public_origin, root)
    return permit


def diagnostic_router(live, keys, connecting, public_origin, root):
    router = APIRouter(prefix="/api/diagnostic")

    @router.get("")
    async def status(request: Request):
        _authorize(request, keys, public_origin, root)
        if not _busy(live, connecting) and diagnostic_channel(public_origin, root):
            await live.diagnostic_restore()
            _authorize(request, keys, public_origin, root)
        busy = _busy(live, connecting)
        return dict(available=not busy, busy=busy, media=bool(_peer(live, public_origin, root)),
                    scenarios=get_args(Scenario), max_ttl=MAX_TTL)

    @router.post("/permit")
    async def grant(request: Request, body: PermitInput):
        _authorize(request, keys, public_origin, root)
        if not ticket_active(live, body.ticket):
            raise HTTPException(403, "Откройте управляющую вкладку")
        if _busy(live, connecting):
            raise HTTPException(409, "Стенд занят")
        peer = _peer(live, public_origin, root) if body.scenario in MEDIA_SCENARIOS else None
        account = live.diagnostic_account() if peer else None
        if body.scenario in MEDIA_SCENARIOS and not account:
            raise HTTPException(409, "Тестовый канал недоступен")
        permit = Permit(secrets.token_urlsafe(32), body, time.monotonic() + PERMIT_SECONDS,
                        peer, account, _bindings(live, body))
        live.diagnostic_permit = permit
        return dict(permit=permit.value, ttl=body.ttl, expires_in=PERMIT_SECONDS)

    return router
