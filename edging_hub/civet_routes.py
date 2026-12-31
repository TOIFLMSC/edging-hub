import sqlite3
from uuid import UUID
from typing import Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, Field

from .civet.browser import BrowserTransport
from .civet_calibration_routes import calibration_router
from .presets import Settings


class SensorAction(BaseModel):
    ticket: str | None = Field(default=None, max_length=100)


class Selection(SensorAction):
    device_id: str = Field(min_length=1, max_length=100)


class Outcome(BaseModel):
    outcome: Literal["ruin", "full", "none"]
    onset_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class RecordingPreference(SensorAction):
    enabled: bool


def civet_router(capture, live, store):
    routes = APIRouter(prefix="/api/civet")
    stream, log = capture.stream, capture.log
    browser = isinstance(stream.transport, BrowserTransport)

    def allow_device_change(ticket):
        peer = stream.transport.peer if browser else None
        if ((live.active() and (ticket is None or ticket != live.owner))
                or (peer is not None and ticket != peer.ticket)):
            raise HTTPException(403, "Доступен только просмотр")

    async def read_log(operation, *args, **kwargs):
        try:
            result = await operation(*args, **kwargs)
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Хранилище Civet временно недоступно") from exc
        if log.error is not None:
            raise HTTPException(503, log.error)
        return result

    def player_status():
        snapshot = capture.status(store.settings().civet_recording)
        if capture.run and capture.run.blind:
            snapshot.update(samples=[],sample=None,age_ms=None)
        return snapshot

    @routes.get("")
    async def status(summary: bool = False):
        snapshot = player_status()
        if summary:
            snapshot.update(samples=[], sample=None, age_ms=None)
        return snapshot

    @routes.post("/scan")
    async def scan(action: SensorAction):
        allow_device_change(action.ticket)
        if browser:
            raise HTTPException(409, "Выберите Civet в диалоге Chrome")
        found = await stream.scan()
        return {"devices": [{"id": device.id, "name": device.name} for device in found], "error": stream.error,
                "selected_id": stream.selected.id if stream.selected else None}

    @routes.post("/connect")
    async def connect(selection: Selection):
        allow_device_change(selection.ticket)
        if browser:
            raise HTTPException(409, "Выберите Civet в диалоге Chrome")
        try:
            await stream.connect(selection.device_id)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        return player_status()

    @routes.post("/refill/reconnect")
    async def reconnect_for_refill(action: SensorAction):
        allow_device_change(action.ticket)
        if browser:
            raise HTTPException(409, "Переподключите Civet через Bluetooth браузера")
        if not live.active() or live.refill_status() != "lost" or stream.selected is None:
            raise HTTPException(409, "Переподключение доступно при потере связи во время подкачки")
        try:
            await stream.connect(stream.selected.id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        if stream.state == "error":
            raise HTTPException(503, stream.error)
        return {"state": stream.state}

    @routes.post("/disconnect")
    async def disconnect(action: SensorAction):
        allow_device_change(action.ticket)
        await stream.close()
        capture.visible = False
        return player_status()

    @routes.put("/recording")
    async def recording_preference(preference: RecordingPreference):
        allow_device_change(preference.ticket)
        saved = store.settings(Settings(civet_recording=preference.enabled))
        capture.change_recording(saved.civet_recording)
        return player_status()

    @routes.get("/recordings")
    async def incomplete():
        return await read_log(log.incomplete)

    @routes.get("/recordings/{game_id}")
    async def recording(game_id: UUID):
        metadata = await read_log(log.metadata, str(game_id))
        if metadata is None:
            raise HTTPException(404, "Запись Civet не найдена")
        return metadata

    @routes.get("/recordings/{game_id}/episodes")
    async def episodes(game_id: UUID):
        return await read_log(log.episodes, str(game_id))

    @routes.post("/recordings/{game_id}/episodes/{episode_id}")
    async def annotate(game_id: UUID, episode_id: UUID, outcome: Outcome):
        try:
            annotated = await capture.calibration.annotate(
                str(game_id), str(episode_id), outcome.outcome, outcome.onset_seconds
            )
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, sqlite3.Error) as exc:
            raise HTTPException(503, "Хранилище Civet временно недоступно") from exc
        if not annotated:
            raise HTTPException(404, "Эпизод не найден в записи Civet")
        return outcome.model_dump()

    @routes.get("/recordings/{game_id}/export")
    async def export(game_id: UUID):
        if log.active and log.active.game_id == str(game_id):
            raise HTTPException(409, "Завершите сессию перед выгрузкой")
        data = await read_log(log.export, str(game_id))
        if data is None:
            raise HTTPException(404, "Запись Civet не найдена")
        return Response(data, media_type="application/x-ndjson",
                        headers={"Content-Disposition": f'attachment; filename="civet-{game_id}.jsonl"',
                                 "Cache-Control": "no-store"})

    @routes.delete("/recordings/{game_id}")
    async def delete(game_id: UUID):
        try:
            removed = await capture.calibration.erase(str(game_id))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(503, str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(503, "Хранилище Civet временно недоступно") from exc
        if not removed:
            raise HTTPException(404, "Запись Civet не найдена")
        return {"deleted": True}

    routes.include_router(calibration_router(capture,live,allow_device_change,read_log))
    return routes
