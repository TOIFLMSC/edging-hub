from pathlib import Path
import asyncio
import logging
import os
import sqlite3
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from time import perf_counter, perf_counter_ns
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.routing import Route

from .account_handy import ConnectionKey, DeviceEdit
from .browser_run import browser_router
from .cache import MIB, MediaCache
from .civet.browser import BrowserTransport
from .civet.capture import CivetCapture
from .civet_routes import civet_router
from .deployment import game_start
from .diagnostic_lab import can_diagnose, diagnostic_router
from .diagnostic_lab_media import LabMedia, bind_profiles
from .duration import estimate_duration
from .handy import StrokeEdit
from .handy_cloud import CloudCredentials, HandyCloudError, MAX_POSITION
from .presets import Preset, Settings, SettingsInput
from .store import Store
from .live import GAME_UI_PROTOCOL, Command, LiveGame
from .media_queue import ReadDelivery
from .player_media import player_media_router
from .prefetch import Prefetch
from .telegram import Telegram, TelegramError
from .telegram_routes import telegram_router
from .web_origin import WebOrigin, public_https_origin


class WebFiles(StaticFiles):
    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


class AudioLevelRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source: UUID
    sequence: Annotated[int, Field(strict=True, gt=0)]
    field: Literal['metronome_volume', 'media_volume']
    value: Annotated[int, Field(strict=True, ge=0, le=100)]


class CivetDeviceEdit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    enabled: bool


class HandyReconnectRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    device: str | None = Field(default=None, min_length=1, max_length=32)
    connection: str | None = Field(default=None, max_length=64)
    ticket: str | None = Field(default=None, max_length=100)
    game: str | None = Field(default=None, max_length=100)
    version: int | None = Field(default=None, ge=0, strict=True)


def create_app(path: Path, *, telegram=None, handy_output=None, handy_cloud=None,
               deployment_root=None, handy_keys=None, public_origin=None, civet_transport=None) -> FastAPI:
    public_origin = public_https_origin(public_origin)
    revision = os.getenv('PULL_CD_REVISION')
    store = Store(path, create=revision is None)
    civet = CivetCapture(path.with_name(path.stem + ".civet.sqlite3"), civet_transport) if civet_transport else None
    live = LiveGame(store, handy_output=handy_output, handy_cloud=handy_cloud, civet=civet)
    telegram = telegram if telegram is not None else Telegram(path.parent)
    delivery = ReadDelivery(store, telegram)
    cache_budget = store.settings().media_cache_mib * MIB
    cache = MediaCache(path.parent / 'media-cache', lambda: cache_budget)
    buffer = Prefetch(telegram, store, cache)
    buffer.reconcile()
    connecting_handy = asyncio.Lock()
    root = deployment_root or path.parent
    bind_profiles(live, handy_keys, connecting_handy)
    lab_media = LabMedia(live, telegram, handy_keys, public_origin, root)

    @asynccontextmanager
    async def lifespan(app):
        if isinstance(telegram, Telegram):
            telegram.catalog()  # Resume refreshes for an already cached account.

        async def drive():
            previous = perf_counter()
            while True:
                started = perf_counter()
                if civet is not None:
                    civet.stream.poll()
                live.tick()
                if lab_media.player:
                    await lab_media.cleanup()
                if handy_cloud is not None and live.handy_selected:
                    elapsed = perf_counter() - started
                    if started - previous >= .15 or elapsed >= .15:
                        logging.getLogger(__name__).warning(
                            'Handy slow game clock interval_ms=%.0f tick_ms=%.0f',
                            (started - previous) * 1000, elapsed * 1000)
                previous = started
                await asyncio.sleep(.025)
        civet_stop = asyncio.Event()
        if civet is not None:
            await civet.log.open()
            await civet.calibration.open()
        civet_writer = asyncio.create_task(civet.log.run(civet_stop)) if civet is not None else None
        async def civet_reports():
            while not civet_stop.is_set():
                await civet.calibration.process()
                await asyncio.sleep(.3)
        reports = asyncio.create_task(civet_reports()) if civet is not None else None
        driver = asyncio.create_task(drive())
        reads = asyncio.create_task(delivery.run())
        downloads = asyncio.create_task(buffer.run(live))
        motor = asyncio.create_task(handy_cloud.run()) if handy_cloud is not None else None
        try:
            yield
        finally:
            live.handy.arm(False)
            driver.cancel()
            reads.cancel()
            downloads.cancel()
            if motor is not None:
                handy_cloud.closed.set()
            try:
                await asyncio.gather(driver, reads, downloads, *([motor] if motor else []), return_exceptions=True)
            finally:
                try:
                    if civet is not None:
                        await civet.stream.close()
                        if civet.log.active is not None:
                            civet.log.finish(civet.log.active.game_id, perf_counter_ns(), "interrupted")
                        civet_stop.set()
                        await civet_writer
                        await reports
                        await civet.log.flush()
                finally:
                    await lab_media.cleanup(force=True)
                    await telegram.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.live = live
    app.include_router(diagnostic_router(live, handy_keys, connecting_handy, public_origin, root))
    app.include_router(browser_router(live,handy_keys,connecting_handy,root,
                                      revision is not None,public_origin))
    app.include_router(telegram_router(telegram))
    app.include_router(player_media_router(live, telegram, delivery, buffer))
    if civet is not None:
        app.include_router(civet_router(civet, live, store))
    if isinstance(civet_transport, BrowserTransport):
        @app.websocket("/api/civet/ws")
        async def civet_bluetooth(ws: WebSocket):
            await civet_transport.serve(ws, civet, live)

    @app.exception_handler(TelegramError)
    async def telegram_error(request, exc):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else {}
        return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers=headers)

    app.add_middleware(lab_media.middleware, handler=telegram_error)
    app.add_middleware(WebOrigin, public_origin=public_origin)

    @app.middleware("http")
    async def local_commands(request: Request, call_next):
        if live.browser_run and request.method not in {"GET", "HEAD"} and (
                request.url.path.startswith(("/api/handy", "/api/devices", "/api/civet/"))):
            return JSONResponse({"detail":"Управление доступно в локальной игре"}, status_code=409)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if origin and origin != WebOrigin.origin(request.scope, public_origin):
                return JSONResponse({"detail": "Недопустимый источник команды"}, status_code=403)
            if request.headers.get("content-type", "").split(";")[0] != "application/json":
                return JSONResponse({"detail": "Требуется JSON"}, status_code=415)
        return await call_next(request)

    @app.get("/api/health")
    def health():
        return {"service": "edging_hub", "stage": 4, "status": "ok", "revision": revision, "account_mode": "local"}

    @app.get("/api/live")
    async def active_game(request: Request):
        active = live.active() and not getattr(live.browser_run, 'diagnostic', False)
        result = {"preset": live.preset, "id": live.game.id} if active else {"preset": None, "id": None}
        if can_diagnose(request, handy_keys, public_origin, root):
            result["diagnostics"] = True
        return result

    @app.post("/api/live/{game}/finish")
    async def finish_game(game: str):
        try:
            return live.finish(game)
        except sqlite3.OperationalError as exc:
            live.storage_failure()
            raise HTTPException(503, "Хранилище временно недоступно") from exc

    @app.post("/api/live")
    async def game_command(cmd: Command, request: Request):
        if cmd.action == 'play' and (cmd.preset == 'diagnostic' or getattr(live, 'diagnostic_locked', lambda: False)()):
            raise HTTPException(409, 'Диагностика требует отдельной вкладки и свободного стенда')
        if live.browser_available and cmd.action == 'play':
            raise HTTPException(409, 'Обновите вкладку для локальной игры')
        if (cmd.action in {"play", "claim"} and request.headers.get("origin")
                and cmd.ui_protocol != GAME_UI_PROTOCOL):
            raise HTTPException(409, "Интерфейс игры устарел. Обновите вкладку (Ctrl+Shift+R) и попробуйте снова.")
        if cmd.action in {'play', 'resume'} and connecting_handy.locked():
            raise HTTPException(409, 'Дождитесь проверки Handy')
        try:
            replaces_telegram = (cmd.action == "shown" and buffer.identity and buffer.identity[:2] == (cmd.game, cmd.ticket)
                                 and not store.has_command(cmd.game, "media:" + cmd.command_id))
            with game_start(deployment_root or path.parent, revision is not None and cmd.action == 'play'):
                state = live.command(cmd)
            if replaces_telegram:
                buffer.record_local_frame(cmd.painted_at)
            return state
        except sqlite3.OperationalError as exc:
            live.storage_failure()
            raise HTTPException(503,"Хранилище временно недоступно") from exc

    @app.websocket("/api/live/ws")
    async def live_updates(ws: WebSocket):
        auth_active = ws.scope.get("auth_active", lambda: True)
        if not auth_active():
            await ws.close(code=1008)
            return
        await ws.accept(subprotocol=ws.scope.get("account_protocol"))
        ticket = live.connect(auth_active)
        receive = asyncio.create_task(ws.receive())
        try:
            await ws.send_json({"ticket":ticket, **live.view(ticket)})
            while True:
                done, _ = await asyncio.wait({receive},timeout=.08)
                if not auth_active():
                    await ws.close(code=1008)
                    break
                if done:
                    message = receive.result()
                    if message["type"] == "websocket.disconnect":
                        break
                    signal = message.get('text')
                    if signal and signal.startswith('clock:'):
                        sent = signal[6:]
                        if len(sent) <= 12 and sent.isascii() and sent.isdecimal():
                            await ws.send_json({'clock_sync': {'sent': int(sent), 'server': perf_counter()}})
                    else:
                        live.handy_signal(ticket, signal)
                    receive = asyncio.create_task(ws.receive())
                await ws.send_json(live.view(ticket))
        except WebSocketDisconnect:
            pass
        finally:
            live.disconnect(ticket)
            receive.cancel()
            with suppress(asyncio.CancelledError, WebSocketDisconnect):
                await receive

    @app.get("/api/history")
    def history():
        return store.history()

    @app.get("/api/history/{key}")
    def result(key: str):
        archived = store.result(key)
        if archived is None:
            raise HTTPException(404, "Завершённая сессия не найдена")
        return archived

    @app.get("/api/defaults")
    def defaults():
        return Preset()

    @app.get("/api/presets")
    def presets():
        return store.list()

    @app.get("/api/presets/{key}/duration-estimate")
    def duration_estimate(key: str, handy: bool = False):
        try:
            preset, _, cap = store.play_config(key)
        except KeyError:
            raise HTTPException(404, "Генератор не найден") from None
        if handy and live.handy_connected():
            cap = min(cap, handy_cloud.maximum_bpm)
        low, high = estimate_duration(preset.model_dump_json(), cap)
        return {"low_seconds": low, "high_seconds": high}

    @app.post("/api/presets", status_code=201)
    def create(preset: Preset):
        return store.save(preset)

    @app.put("/api/presets/{key}")
    def update(key: str, preset: Preset, if_match: Annotated[int, Header(ge=1, le=2**63 - 1)]):
        try:
            return store.save(preset, key, if_match)
        except KeyError:
            raise HTTPException(404, "Генератор не найден")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/handy")
    async def handy_settings():
        if handy_cloud is not None:
            connected = live.handy_connected()
            managed = handy_keys.status() if handy_keys is not None else {}
            reconnect = (managed['application_configured'] and managed['saved_connection_key']
                         if managed else handy_cloud.can_reconnect)
            device = handy_keys.selected() if handy_keys is not None else None
            return {'stroke': device.stroke if device else handy_cloud.stroke, 'mock': False, 'cloud': True,
                    'ready': connected, 'message': live.handy_status(), 'max_stroke': MAX_POSITION,
                    'can_reconnect': reconnect, **managed,
                    'connection_id': handy_cloud.connection_id if connected else None,
                    'device': device.view() if device else None,
                    'max_bpm': handy_cloud.maximum_bpm if connected else None}
        return {"stroke": live.handy.stroke, "mock": live.handy.available}

    if handy_cloud is not None:
        async def connect_handy(credentials=None, *, binding=None, session=None, device_id=None,
                                auth_active=lambda: True):
            # An older click must not wait in a queue and reconnect after an explicit stop.
            if connecting_handy.locked():
                raise HTTPException(409, 'Дождитесь текущей проверки Handy')
            async with connecting_handy:
                if not auth_active():
                    raise HTTPException(403, 'Соединение устарело')
                if session is None and live.active():
                    raise HTTPException(409, 'Подключите Handy перед началом игры')
                if device_id is not None:
                    choose_device(device_id)
                    if handy_cloud.device_id == device_id and handy_cloud.available:
                        return await handy_settings()
                if binding is not None:
                    device = handy_keys.selected()
                    connection = handy_cloud.connection_id if live.handy_connected() else None
                    if device is None or (device.id, connection) != (binding.device, binding.connection):
                        raise HTTPException(409, "Выбранное устройство изменилось")
                attempt = live.begin_handy_reconnect(session.ticket, session.game, session.version) if session else None

                def still_requested():
                    return auth_active() and (attempt is None or attempt is live.handy_reconnect)

                try:
                    if attempt is not None:
                        await handy_cloud.wait_for_stop()
                        if not still_requested():
                            raise HTTPException(409, 'Переподключение в этой сессии отменено')
                    if handy_keys is None:
                        await handy_cloud.configure(credentials, recheck=attempt is not None)
                    else:
                        await handy_keys.configure(handy_cloud, still_requested=still_requested)
                    if attempt is not None:
                        if not auth_active():
                            raise HTTPException(403, 'Соединение устарело')
                        live.confirm_handy_reconnect(attempt, session.ticket)
                except HandyCloudError as exc:
                    raise HTTPException(409, str(exc)) from None
                except sqlite3.Error:
                    raise HTTPException(503, 'Не удалось сохранить ключ подключения Handy') from None
                finally:
                    if attempt is not None and attempt is live.handy_reconnect and attempt.connection_id is None:
                        live.handy_reconnect = None
            return await handy_settings()

        @app.post('/api/handy/cloud/reconnect')
        async def reconnect_handy(request: Request, selection: HandyReconnectRequest | None = None):
            binding = None
            supplied = selection.model_fields_set if selection else set()
            if handy_keys is not None:
                if selection is None or selection.device is None or 'connection' not in supplied:
                    raise HTTPException(422, 'Укажите выбранное устройство Handy')
                binding = selection
            session = selection if supplied & {'ticket', 'game', 'version'} else None
            return await connect_handy(binding=binding, session=session,
                                       auth_active=request.scope.get('auth_active', lambda: True))

        @app.post('/api/handy/cloud')
        async def configure_handy(request: Request):
            if handy_keys is not None:
                raise HTTPException(409, 'Добавьте Handy в каталоге устройств аккаунта')
            if live.active():
                raise HTTPException(409, 'Подключите Handy перед началом игры')
            try:
                payload = await request.json()
                credentials = CloudCredentials.model_validate(payload)
            except ValueError:
                raise HTTPException(422, 'Проверьте данные подключения Handy') from None
            return await connect_handy(credentials)

    if handy_keys is not None:
        accounts, account_id = handy_keys.accounts, handy_keys.account_id
        handy_cloud.mark_motion = handy_keys.mark_motion

        def require_device(device_id):
            device = accounts.device(account_id, device_id)
            if device is None:
                raise HTTPException(404, "Устройство не найдено")
            return device

        def require_quiet_device(*, allow_unconfirmed=False):
            if live.active():
                raise HTTPException(409, "Завершите игру перед сменой устройства")
            try:
                handy_cloud.require_quiet(allow_unconfirmed=allow_unconfirmed)
            except HandyCloudError as exc:
                raise HTTPException(409, str(exc)) from None

        def choose_device(device_id):
            device = require_device(device_id)
            if not device.selected:
                previous = handy_keys.selected()
                # Only detach the known previous drive. Any pending stop stays on its registry row.
                detach_previous = previous is not None and previous.id == handy_cloud.device_id
                require_quiet_device(allow_unconfirmed=detach_previous)
                device = accounts.select_device(account_id, device_id)
                handy_cloud.disconnect(allow_unconfirmed=detach_previous)
                handy_cloud.set_stroke(device.stroke)
            return device

        @app.get("/api/devices")
        def devices():
            return {"devices": [device.view() | {
                "ready": device.id == handy_cloud.device_id and live.handy_connected(),
                "limit_bpm": (handy_cloud.hardware_bpm if device.id == handy_cloud.device_id and live.handy_connected()
                              else None),
            } for device in accounts.devices(account_id)],
                    "civet": store.civet_device() if live.civet_browser else None,
                    "application_configured": handy_keys.status()["application_configured"], "active": live.active()}

        def require_civet_edit():
            if not live.civet_browser:
                raise HTTPException(403, "Civet недоступен в этом профиле")
            if live.active() or live.browser_run is not None:
                raise HTTPException(409, "Завершите игру перед сменой устройства")

        @app.put("/api/devices/civet")
        async def save_civet_device(edit: CivetDeviceEdit):
            require_civet_edit()
            return store.civet_device(enabled=edit.enabled)

        @app.delete("/api/devices/civet")
        async def remove_civet_device():
            require_civet_edit()
            return store.civet_device(remove=True)

        @app.post("/api/devices/handy")
        async def pair_device(request: Request):
            try:
                key = ConnectionKey.model_validate(await request.json()).connection_key
            except ValueError:
                raise HTTPException(422, "Проверьте ключ подключения Handy") from None
            try:
                result = await handy_keys.pair(handy_cloud, key, store.settings())
                return result.view()
            except HandyCloudError as exc:
                raise HTTPException(409, str(exc)) from None
            except sqlite3.Error:
                raise HTTPException(503, "Не удалось сохранить устройство") from None

        @app.patch("/api/devices/{device_id}")
        async def edit_device(device_id: str, edit: DeviceEdit):
            async with connecting_handy:
                device = require_device(device_id)
                changes_motion = edit.stroke is not None or edit.max_bpm is not None
                if device.selected and changes_motion:
                    require_quiet_device()
                if device.id == handy_cloud.device_id and live.handy_connected():
                    try:
                        if edit.stroke is not None:
                            handy_cloud.validate_stroke(edit.stroke)
                    except HandyCloudError as exc:
                        raise HTTPException(422, str(exc)) from None
                    if (edit.max_bpm is not None and edit.max_bpm > handy_cloud.hardware_bpm
                            and edit.max_bpm != device.max_bpm):
                        raise HTTPException(422, f"Предел устройства — {handy_cloud.hardware_bpm} BPM")
                saved = accounts.update_device(account_id, device_id, stroke=edit.stroke,
                                               max_bpm=edit.max_bpm, label=edit.label)
                if saved.id == handy_cloud.device_id and changes_motion:
                    handy_cloud.set_stroke(saved.stroke)
                    handy_cloud.user_max_bpm = saved.max_bpm
                return saved.view()

        @app.post("/api/devices/{device_id}/select")
        async def select_device(device_id: str):
            async with connecting_handy:
                return choose_device(device_id).view()

        @app.post("/api/devices/{device_id}/connect")
        async def connect_device(device_id: str, request: Request):
            return await connect_handy(device_id=device_id, auth_active=request.scope.get("auth_active", lambda: True))

        @app.post("/api/devices/{device_id}/disconnect")
        async def disconnect_device(device_id: str):
            async with connecting_handy:
                device = require_device(device_id)
                attached = handy_cloud.device_id == device_id
                if attached or device.selected:
                    require_quiet_device(allow_unconfirmed=attached)
                    accounts.unselect_device(account_id, device_id)
                if attached:
                    handy_cloud.disconnect(allow_unconfirmed=True)
                    handy_cloud.set_stroke(store.settings().handy_stroke)
                return await handy_settings()

        @app.delete("/api/devices/{device_id}")
        async def delete_device(device_id: str):
            async with connecting_handy:
                device = require_device(device_id)
                if device.selected or device.id == handy_cloud.device_id:
                    require_quiet_device()
                if not accounts.remove_device(account_id, device_id):
                    raise HTTPException(409, "Остановка устройства не подтверждена")
                if device.selected or device.id == handy_cloud.device_id:
                    handy_cloud.disconnect()
                    handy_cloud.set_stroke(store.settings().handy_stroke)
                return {"removed": True}

    @app.put("/api/handy")
    async def update_handy(edit: StrokeEdit):
        if connecting_handy.locked():
            raise HTTPException(409, "Дождитесь проверки подключения Handy")
        if edit.ticket is not None and edit.ticket not in live.tickets:
            raise HTTPException(403, "Соединение устарело")
        if live.active():
            if live.owner is None or live.owner != edit.ticket:
                raise HTTPException(403, "Измените ход из управляющей вкладки игры")
            if live.game.id != edit.game:
                raise HTTPException(409, "Сессия сменилась")
        elif edit.game is not None:
            raise HTTPException(409, "Сессия завершена")
        if handy_cloud is not None:
            try:
                handy_cloud.validate_stroke(edit.stroke)
            except HandyCloudError as exc:
                raise HTTPException(422, str(exc)) from None
        try:
            device = handy_keys.selected() if handy_keys is not None else None
            if handy_keys is not None:
                connection = handy_cloud.connection_id if live.handy_connected() else None
                if edit.device != (device.id if device else None) or edit.connection != connection:
                    raise HTTPException(409, "Выбранное устройство изменилось")
            if device:
                saved_stroke = accounts.update_device(account_id, device.id, stroke=edit.stroke).stroke
            else:
                saved_stroke = store.settings(Settings(handy_stroke=edit.stroke)).handy_stroke
        except sqlite3.OperationalError as exc:
            raise HTTPException(503, "Хранилище временно недоступно") from exc
        live.handy.set_stroke(saved_stroke)
        return await handy_settings()

    @app.get("/api/settings", response_model=SettingsInput)
    def settings():
        return store.settings()

    audio_sequences: OrderedDict[tuple[UUID, str], int] = OrderedDict()

    @app.put("/api/settings/audio", response_model=SettingsInput)
    async def update_audio_level(value: AudioLevelRequest):
        # Concurrent keepalive requests can arrive out of order, including as a tab closes.
        key = value.source, value.field
        if value.sequence <= audio_sequences.get(key, 0):
            return store.settings()
        saved = store.settings(SettingsInput(**{value.field: value.value}))
        live.set_audio_levels(saved)
        audio_sequences[key] = value.sequence
        audio_sequences.move_to_end(key)
        if len(audio_sequences) > 128:
            audio_sequences.popitem(last=False)
        return saved

    @app.put("/api/settings", response_model=SettingsInput)
    async def update_settings(value: SettingsInput):
        nonlocal cache_budget
        if target := value.telegram_repost:
            target.title = await telegram.repost_channel(target.peer, expected_account=target.account)
        if (handy_keys is None and "max_bpm" in value.model_fields_set and live.handy_connected()
                and value.max_bpm > handy_cloud.maximum_bpm and value.max_bpm != store.settings().max_bpm):
            raise HTTPException(422, f'Потолок подключённого Handy — {handy_cloud.maximum_bpm} BPM')
        saved = store.settings(value)
        if value.model_fields_set & {"metronome_volume", "media_volume"}:
            live.set_audio_levels(saved)
        if "telegram_repost" in value.model_fields_set:
            live.set_repost_target(saved.telegram_repost)
        if "media_file_limit_mib" in value.model_fields_set:
            buffer.set_file_limit(saved.media_file_limit_mib * MIB)
        budget = saved.media_cache_mib * MIB
        if budget != cache_budget:
            cache_budget = budget
            cache.trim()
            buffer.changed.set()
        return saved

    files = WebFiles(directory=Path(__file__).with_name("web"), html=True)
    app.router.routes.append(Route("/{asset:path}", files, methods=["GET", "HEAD"], name="web"))
    return app
