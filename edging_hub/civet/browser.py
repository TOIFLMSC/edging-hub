"""Civet transport for a single authorized Web Bluetooth tab."""

import asyncio
from collections import deque
from contextlib import suppress
from hashlib import sha256
from secrets import token_urlsafe
from struct import Struct

import sys
if sys.platform != 'emscripten':
    from fastapi import WebSocket, WebSocketDisconnect
else:
    WebSocket, WebSocketDisconnect = object, ConnectionError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .transport import Device

BROWSER_SOURCE = "web-bluetooth"
# Per-link counter, performance.now(), loop lag, WS backlog, visibility flags.
TIMING = Struct("!IdIHB")
LOCAL = Struct("!dBBH")  # echoed server clock, observer status, decisions, hold ms
WAVE_STATES = ("off", "stabilizing", "warmup", "insufficient_samples", "cadence", "step",
               "flat", "returned", "rejected", "pending", "confirmed")


class BrowserHello(BaseModel):
    model_config = ConfigDict(extra="forbid")
    timing: bool = Field(default=False, strict=True)
    local: bool = Field(default=False, strict=True)
    ticket: str = Field(min_length=1, max_length=100)
    device: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9+/_=-]+$")


class BrowserReply(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int = Field(strict=True, gt=0)
    ok: bool = Field(strict=True)
    battery: int | None = Field(default=None, strict=True, ge=0, le=100)


class BrowserConnection:
    def __init__(self, socket, hello):
        self.socket = socket
        self.ticket = hello.ticket
        self.timing = hello.timing
        self.local = hello.local
        self.clocks = deque(maxlen=512)
        self.ack = 0
        self.link_id = token_urlsafe(16)
        fingerprint = sha256(("edging-hub-civet-browser:" + hello.device).encode()).hexdigest()
        self.device = Device(fingerprint, "Civet · Bluetooth браузера", fingerprint)
        self.closed = False
        self.on_disconnect = None
        self.listener = None
        self.pending = None
        self.sequence = 0
        self.charge = None

    def binding(self, gaps):
        return f"{self.link_id}:{gaps}"

    def uplink(self, now, capture):
        if not self.local or self.closed:
            return None
        self.clocks.append(now)
        observing = bool(capture.run and capture.run.mode == "service" and capture.enabled
                         and not capture.refill.state and capture.live_phase != "paused")
        return dict(ack=self.ack, state=capture.stream.state, observe=observing)

    async def request(self, kind, **fields):
        if self.closed or self.pending is not None:
            raise ConnectionError("Civet Bluetooth connection is unavailable")
        self.sequence += 1
        future = asyncio.get_running_loop().create_future()
        self.pending = future
        try:
            async with asyncio.timeout(12 if kind == "open" else 2):
                await self.socket.send_json({"type":kind, "id":self.sequence, **fields})
                answer = await future
            if answer is None or not answer.ok:
                raise ConnectionError("Civet Bluetooth command was not confirmed")
            return answer
        except (ConnectionError, TimeoutError, WebSocketDisconnect, RuntimeError, asyncio.CancelledError):
            self.drop()
            raise
        finally:
            self.pending = None

    def accept_frame(self, message):
        raw = message.get("bytes")
        if raw is not None:
            if self.timing:
                size = TIMING.size + (LOCAL.size if self.local else 0)
                if not 1 <= len(raw) - size <= 64:
                    return False
                seq, ms, lag, queued, flags = TIMING.unpack_from(raw)
                if not seq or not 0 <= ms <= 2**53 or flags >= 6:
                    return False
                timing = dict(seq=seq, callback_ms=ms, loop_lag_ms=lag, queued_bytes=queued,
                              hidden=bool(flags & 1), indicator=("hidden", "unavailable", "fresh")[flags >> 1])
                if self.local:
                    stamp, code, bits, held = LOCAL.unpack_from(raw, TIMING.size)
                    if code >= len(WAVE_STATES) or bits > 3 or seq <= self.ack:
                        return False
                    self.ack = seq
                    timing["echo_ns"] = round(stamp * 1e9) if stamp in self.clocks else 0
                    if code:
                        timing["wave"] = dict(status=WAVE_STATES[code], v2=bool(bits & 1),
                                              v21=bool(bits & 2), held_ms=held)
                if self.listener is not None:
                    self.listener(raw[size:], timing)
                return True
            if not 1 <= len(raw) <= 64:
                return False
            if self.listener is not None:
                self.listener(raw)
            return True
        text = message.get("text") or ""
        if not 1 <= len(text) <= 256:
            return False
        try:
            reply = BrowserReply.model_validate_json(text)
        except ValidationError:
            return False
        if self.pending is None or self.pending.done() or reply.id != self.sequence:
            return False
        self.pending.set_result(reply)
        return True

    async def subscribe(self, notify):
        self.listener = notify

    async def write(self, command):
        await self.request("write", data=list(command))

    async def unsubscribe(self):
        self.listener = None

    async def close(self):
        self.drop()

    async def battery(self):
        return self.charge

    def drop(self):
        if self.closed:
            return
        self.closed = True
        self.listener = None
        if self.pending is not None and not self.pending.done():
            self.pending.set_result(None)
        if self.on_disconnect is not None:
            self.on_disconnect()


class BrowserTransport:
    source = BROWSER_SOURCE

    def __init__(self):
        self.peer = None

    async def scan(self):
        peer = self.peer
        return [peer.device] if peer is not None and not peer.closed else []

    async def connect(self, device_id, on_disconnect):
        peer = self.peer
        if peer is None or peer.closed or peer.device.id != device_id or peer.on_disconnect is not None:
            raise ConnectionError("No matching Civet Bluetooth tab")
        peer.on_disconnect = on_disconnect
        response = await peer.request("open")
        peer.charge = response.battery
        return peer

    async def serve(self, ws: WebSocket, capture, live):
        authenticated = ws.scope.get("auth_active", lambda: True)

        def allowed(ticket):
            return (authenticated() and ticket in live.tickets
                    and (not live.active() or live.owner == ticket))

        if not authenticated() or self.peer is not None:
            await ws.close(code=1008)
            return
        await ws.accept(subprotocol=ws.scope.get("account_protocol"))
        peer = setup = None
        try:
            opening = await asyncio.wait_for(ws.receive(), 5)
            text = opening.get("text") or ""
            if not 1 <= len(text) <= 512:
                return
            hello = BrowserHello.model_validate_json(text)
            if hello.local and not hello.timing:
                return
            if self.peer is not None or not allowed(hello.ticket):
                return
            candidate = BrowserConnection(ws, hello)
            if live.active() and live.civet_handy_device not in {None, candidate.device.fingerprint}:
                await ws.send_json({"type":"error","message":"Для другого Civet начните новую сессию"})
                return
            peer = self.peer = candidate

            async def setup_stream():
                await capture.stream.scan()
                await capture.stream.connect(peer.device.id)
                if allowed(peer.ticket) and not peer.closed and capture.stream.state in {"waiting", "streaming"}:
                    await ws.send_json({"type":"ready","link_id":peer.binding(capture.stream.gaps)})
                    return True
                if not peer.closed:
                    await ws.send_json({"type":"error","message":capture.stream.error})
                return False

            setup = asyncio.create_task(setup_stream())
            while not peer.closed and allowed(peer.ticket):
                if setup.done() and not setup.result():
                    break
                try:
                    message = await asyncio.wait_for(ws.receive(), .2)
                except TimeoutError:
                    continue
                if (message["type"] == "websocket.disconnect" or not allowed(peer.ticket)
                        or not peer.accept_frame(message)):
                    break
        except (WebSocketDisconnect, TimeoutError, ValidationError, ConnectionError):
            pass
        finally:
            if peer is not None:
                peer.drop()
                if setup is not None:
                    setup.cancel()
                    await asyncio.gather(setup, return_exceptions=True)
                if self.peer is peer:
                    await capture.stream.close()
                    self.peer = None
            with suppress(WebSocketDisconnect, RuntimeError):
                await ws.close(code=1008 if peer is None else 1000)
