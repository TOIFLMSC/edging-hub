"""Controller-only, short-lived offers. Downloading or preparing a frame is read-only."""
import asyncio
import os
import sqlite3
from time import monotonic
from urllib.parse import quote
from secrets import token_urlsafe

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .cache import NoDiskSpace
from .media_queue import needs_video_probe
from .prefetch import Offer
from .telegram import TelegramError
from .video import video_duration


class VisibleFrame(BaseModel):
    elapsed: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    painted_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class Repost(BaseModel):
    selection: str = Field(max_length=100)
    clicked_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class MediaFile(StreamingResponse):
    def __init__(self, stream, released, **kwargs):
        self.stream = stream
        self.released = released
        super().__init__(iter(lambda: stream.read(256 * 1024), b""), **kwargs)
        self.headers["Content-Length"] = str(os.fstat(stream.fileno()).st_size)

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            try:
                self.stream.close()
            finally:
                self.released()


def player_media_router(live, telegram, delivery, buffer):
    router = APIRouter(prefix="/api/telegram")
    lock = asyncio.Lock()
    replay_intent = None

    def controller(request, *, acknowledging=False):
        ticket = request.headers.get("x-controller")
        game = request.headers.get("x-session")
        if not ticket or ticket != live.owner or ticket not in live.tickets:
            raise HTTPException(403, "Управление в другой вкладке")
        if not live.active() or game != live.game.id:
            raise HTTPException(409, "Сессия сменилась")
        if live.retry_at is not None or (not acknowledging and live.state["phase"] in {"paused", "question"}):
            raise HTTPException(409, "Показ приостановлен")
        return game, ticket

    def current(request, *, acknowledging=False):
        game, ticket = controller(request, acknowledging=acknowledging)
        if not buffer.identity or buffer.identity[:2] != (game, ticket):
            raise HTTPException(409, "Предложение устарело")
        if buffer.identity[2] != telegram.linked_account():
            buffer.retire()
            raise HTTPException(409, 'Аккаунт Telegram сменился')
        return request.headers.get("x-offer")

    def matches(token):
        offer = buffer.queue.offer
        if not token or not offer or offer.token != token:
            raise HTTPException(409, "Предложение устарело")
        return offer

    @router.post('/prepare/{preset_id}')
    async def prepare(preset_id: str):
        try:
            preset, _, _ = live.store.play_config(preset_id)
        except KeyError:
            raise HTTPException(404, 'Генератор не найден') from None
        if not preset.media.sources or not preset.media.formats:
            return dict(ready=0, planned=0, message=None, playable=False)
        account = await telegram.account()
        if not account:
            raise HTTPException(409, 'Подключите аккаунт Telegram в настройках')
        async with lock:
            if live.active():
                if buffer.queue and live.preset == preset_id and buffer.queue.account == account:
                    return buffer.status(launch=True)
                return dict(ready=0, planned=0, message='Медиа готовятся для текущей игры', playable=False)
            buffer.prepare(account, preset_id, preset.media)
            return buffer.status(launch=True)

    async def bind(request):
        async with lock:
            game, ticket = controller(request)
            if not live.media.sources or not live.media.formats:
                return None
            account = await telegram.account()
            controller(request)
            if not account:
                raise HTTPException(409, "Подключите аккаунт Telegram в настройках", headers={"Retry-After": "5"})
            identity = (game, ticket, account)
            if identity != buffer.identity:
                buffer.retire()
                buffer.prepare(account, live.preset, live.media)
                buffer.identity = identity
                buffer.changed.set()
            buffer.bind_history(game, account)
            return identity

    @router.post("/next")
    async def next_media(request: Request):
        nonlocal replay_intent
        old_intent = replay_intent
        identity = await bind(request)
        if not identity:
            return Response(status_code=204)
        if request.headers.get("x-media-queue") == "next":
            async with lock:
                current(request)
                if old_intent is replay_intent and old_intent and old_intent[0] == identity:
                    replay_intent = None
                    if buffer.queue.offer and buffer.queue.offer.replay_index is not None:
                        buffer.finish_offer()
        deadline = monotonic() + .3
        while True:
            async with lock:
                current(request)
                offer = buffer.select()
                regular_offer = offer and offer.replay_index is None
                if not regular_offer and monotonic() >= deadline:
                    return JSONResponse(buffer.status(), status_code=202, headers={
                        'Cache-Control': 'no-store', 'X-History-Count': str(len(buffer.history))})
            if regular_offer and (response := await media_file(request, offer)):
                return response
            await asyncio.sleep(.025)

    @router.post("/replay/{index}")
    async def replay(request: Request, index: int):
        nonlocal replay_intent
        identity = await bind(request)
        async with lock:
            current(request)
            if not identity or not 0 <= index < len(buffer.history):
                raise HTTPException(404, "Кадр отсутствует в истории этой сессии")
            queue = buffer.queue
            peer, message, shown_key = buffer.history[index]
            intent = replay_intent = (identity, object())
        item = await telegram.attachment(peer, message, expected_account=queue.account)
        async with lock:
            current(request)
            if buffer.queue is not queue or intent is not replay_intent:
                raise HTTPException(409, "Очередь сменилась")
            if (not item or item.kind not in queue.settings.formats or item.size > queue.file_limit
                    or (item.kind == "video" and item.duration > queue.settings.video_limit)):
                raise HTTPException(404, "Вложение больше недоступно")
            key = buffer.file_key(peer, item)
            if key != shown_key:
                raise HTTPException(404, "Вложение изменилось после показа")
            if queue.offer:
                buffer.finish_offer()
            offer = queue.offer = Offer(peer, item, token_urlsafe(32), replay_index=index, pinned=False)
            if buffer.cache.large and buffer.cache.large != key:
                buffer.cache.cancel_unleased(buffer.cache.large)
        try:
            await restore(request, queue, offer, key)
            if response := await media_file(request, offer):
                return response
            raise HTTPException(409, "Файл больше недоступен")
        except BaseException:
            async with lock:
                if buffer.queue is queue and queue.offer is offer:
                    buffer.finish_offer()
            raise

    async def restore(request, queue, offer, key):
        item = offer.item
        deadline = monotonic() + 5
        while True:
            async with lock:
                current(request)
                matches(offer.token)
                if item.size > queue.file_limit:
                    raise HTTPException(409, "Лимит файла изменился")
                if path := buffer.cache.ready(key, item):
                    buffer.cache.pin(key)
                    offer.pinned = True
                    break
                if key not in buffer.cache.tasks:
                    try:
                        buffer.cache.start(key, item, buffer.download(queue, offer.peer, item), allow_large=True)
                    except NoDiskSpace as exc:
                        raise HTTPException(507, "Недостаточно места на диске") from exc
                pending = buffer.cache.tasks.get(key)
            if pending:
                try:
                    await asyncio.shield(pending)
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    raise HTTPException(409, "Загрузка кадра была прервана") from None
            elif monotonic() >= deadline:
                raise HTTPException(409, "Кэш занят. Попробуйте снова")
            else:
                await asyncio.sleep(.05)
        if needs_video_probe(item):
            try:
                offer.duration = await video_duration(path)
            except ValueError as exc:
                raise HTTPException(404, "Не удалось определить длительность видео") from exc
            if offer.duration > queue.settings.video_limit:
                raise HTTPException(404, "Видео превышает лимит длительности")

    def skip_in_plan():
        try:
            buffer.skip()
        except sqlite3.OperationalError as exc:
            raise HTTPException(503, "Хранилище временно недоступно") from exc

    async def media_file(request, offer):
        async with lock:
            current(request)
            matches(offer.token)
            key = buffer.file_key(offer.peer, offer.item)
            path = buffer.cache.ready(key, offer.item)
            if not path:
                buffer.finish_offer()
                return None
            stream = path.open('rb')
            buffer.cache.pin(key)
        try:
            duration = await buffer.duration(offer, path)
            async with lock:
                current(request)
                matches(offer.token)
                notice = buffer.message()
            return MediaFile(stream, lambda: buffer.cache.release(key), media_type=offer.item.mime,
                             headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
                                      'X-Offer': offer.token, 'X-Media-Kind': offer.item.kind,
                                      'X-Media-Duration': str(duration), 'X-Media-Notice': quote(notice or ''),
                                      'X-History-Count': str(len(buffer.history)),
                                      **({'X-History-Index': str(offer.replay_index)}
                                         if offer.replay_index is not None else {})})
        except BaseException as exc:
            stream.close()
            buffer.cache.release(key)
            if not isinstance(exc, ValueError):
                raise
            async with lock:
                current(request)
                if buffer.queue.offer is offer:
                    skip_in_plan()
            return None

    @router.post("/ready")
    async def ready(request: Request):
        async with lock:
            offer = matches(current(request))
            queue = buffer.queue
        try:
            unread = offer.replay_index is not None or await queue.unread(offer.peer, offer.item)
            item = (await telegram.attachment(offer.peer, offer.item.id, expected_account=queue.account)
                    if unread else None)
        except TelegramError as exc:
            async with lock:
                matches(current(request))
                buffer.defer(exc)
            raise
        async with lock:
            matches(current(request))
            if not unread:
                buffer.replace_offer()
                raise HTTPException(409, "Сообщение уже прочитано")
            if item != offer.item:
                if offer.replay_index is not None:
                    buffer.finish_offer()
                    raise HTTPException(409, 'Вложение Telegram изменилось')
                if not buffer.replace_offer(item):
                    raise HTTPException(409, 'Вложение Telegram изменилось')
            elif item is not None:
                offer.item = item
            if offer.ready_at is None:
                offer.ready_at = live.state['elapsed']
            return Response(status_code=204, headers={'X-Media-Link': item.link} if item and item.link else None)

    @router.post("/defer")
    async def defer(request: Request):
        async with lock:
            offer = matches(current(request))
            if offer.shown_at is not None:
                raise HTTPException(409, "Показ уже подтверждается")
            # A browser-side failure should not keep the head of this source
            # blocked. Skipping updates the plan without recording a display.
            skip_in_plan()
            return Response(status_code=204)

    @router.post("/shown")
    async def shown(request: Request, frame: VisibleFrame):
        async with lock:
            token = current(request, acknowledging=True)
            if buffer.last_receipt and token == buffer.last_receipt.token:
                return viewing_position(buffer.last_receipt.history_index)
            offer = matches(token)
            if offer.ready_at is None:
                raise HTTPException(409, "Показ ещё не подготовлен")
            if offer.shown_at is None:
                latest = live.state['elapsed']
                offer.shown_at = latest if frame.elapsed is None else max(offer.ready_at, min(frame.elapsed, latest))
                offer.painted_at = frame.painted_at
            try:
                index = buffer.confirm(live.game.id, offer.shown_at)
            except sqlite3.OperationalError as exc:
                raise HTTPException(503, "Хранилище временно недоступно") from exc
            delivery.wake.set()
            return viewing_position(index)

    def viewing_position(index):
        return Response(status_code=204, headers={'X-History-Count': str(len(buffer.history)),
                                                 'X-History-Index': str(index)})

    @router.post("/skip")
    async def skip(request: Request):
        async with lock:
            token = current(request)
            if buffer.last_receipt and token == buffer.last_receipt.token:
                return Response(status_code=204)
            offer = matches(token)
            if offer.ready_at is None:
                raise HTTPException(409, "Показ ещё не подготовлен")
            try:
                if offer.shown_at is None:
                    buffer.skip()
                else:
                    buffer.confirm(live.game.id, offer.shown_at)
                    delivery.wake.set()
            except sqlite3.OperationalError as exc:
                raise HTTPException(503, "Хранилище временно недоступно") from exc
            return Response(status_code=204)

    @router.post('/repost')
    async def repost(request: Request, body: Repost):
        async with lock:
            token = current(request)
            receipt = buffer.repost_receipt(token, body.clicked_at)
            target = live.repost_target
            if live.repost_locked() or not receipt or not buffer.valid_repost_frame(receipt):
                raise HTTPException(409, 'Это медиа сейчас недоступно для репоста')
            if not target or target.account != buffer.queue.account or body.selection != live.repost_selection:
                raise HTTPException(409, 'Проверьте канал для репостов в настройках Telegram')
            if target.peer in receipt.repost.sent:
                return Response(status_code=204)
            if target.peer in receipt.repost.sending:
                raise HTTPException(409, 'Репост уже отправляется')
            receipt.repost.sending.add(target.peer)
            generation = buffer.generation

        def authorize():
            current(request)
            # A restored player or reselected channel does not reauthorize an older send.
            if (live.repost_locked() or buffer.generation != generation or live.repost_selection != body.selection
                    or not buffer.valid_repost_frame(receipt)):
                raise HTTPException(409, 'Канал или состояние игры изменились до отправки')

        try:
            await telegram.repost(receipt.peer, receipt.item, target.peer, receipt.repost.key,
                                  expected_account=target.account, authorize=authorize)
            receipt.repost.sent.add(target.peer)
        finally:
            receipt.repost.sending.discard(target.peer)
        return Response(status_code=204)

    @router.post('/release')
    async def release(request: Request):
        async with lock:
            ticket = request.headers.get('x-controller')
            game = request.headers.get('x-session')
            if buffer.identity and buffer.identity[:2] == (game, ticket):
                token = request.headers.get('x-offer')
                if buffer.queue.offer and buffer.queue.offer.token == token:
                    buffer.finish_offer()
                else:
                    buffer.release(token)
        return Response(status_code=204)

    return router
