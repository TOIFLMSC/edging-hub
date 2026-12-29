"""One local game; socket lifetime owns the capability used by its HTTP commands."""
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass
import logging
from secrets import token_urlsafe
import sqlite3
from time import perf_counter, perf_counter_ns
from typing import Literal
from uuid import uuid4

import sys
if sys.platform == "emscripten":
    class HTTPException(Exception):
        def __init__(self, status, detail):
            super().__init__(detail)
else:
    from fastapi import HTTPException
from pydantic import BaseModel, Field

from .audio import GAME_PREVIEW_LEAD, Metronome
from .civet.browser import BrowserConnection, BrowserTransport
from .civet.capture import CONNECTED
from .handy import HandyPlayback, StrokeRange
from .handy_cloud import HORIZON, MAX_BROWSER_DELAY_MS, POINT_INTERVAL, HandyCloudError
from .presets import SettingsInput
from .session import Session


GAME_UI_PROTOCOL = 5  # The controller no longer pauses when the tab is hidden.
CIVET_HANDY_WAIT_S = 500  # Wall time per Edge, including pauses and reconnects.
log = logging.getLogger('uvicorn.error')


class InputClock(BaseModel):
    at: float = Field(ge=0, allow_inf_nan=False)
    uncertainty_ms: float = Field(ge=0, le=1000, allow_inf_nan=False)


class Command(BaseModel):
    ticket: str = Field(max_length=100)
    command_id: str = Field(min_length=1,max_length=128)
    action: Literal["play","claim","pause","resume","E","R","O","continue","end","volume","shown",
                    "wait_for_e","enable_edge_timer","confirm_edge","confirm_full",
                    "confirm_ruin_active","confirm_lube","handy_stop","stop_session","civet_false_edge",
                    "civet_refill_done"]
    preset: str | None = None
    game: str | None = None
    ui_protocol: int | None = None
    level: int | None = Field(default=None,ge=0,le=100)
    painted_at: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    handy: bool = False
    handy_stroke: StrokeRange | None = None
    handy_connection: str | None = Field(default=None, max_length=64)
    civet_mode: Literal["battle", "service"] = "battle"
    civet_blind: bool = False
    civet_use: Literal["record","prompt","auto"] = "record"
    civet_candidate: str | None = Field(default=None, max_length=64)
    civet_browser_link: str | None = Field(default=None, min_length=1, max_length=64)
    input_clock: InputClock | None = None


@dataclass
class HandyReconnect:
    connection_id: str | None = None
    civet_link: tuple[BrowserConnection, int] | None = None


class LiveGame:
    # Called only on the ASGI event loop. No await between authorization and mutation.
    def __init__(self, store, *, handy_output=None, handy_cloud=None, civet=None):
        self.store = store
        self.browser_run = None
        self.browser_available = False
        self.civet = civet
        self.civet_hint = None
        self.civet_wait_since = None
        self.civet_stop_reason = None
        self.civet_refill_commands = set()
        self.civet_browser = civet is not None and isinstance(civet.stream.transport, BrowserTransport)
        self.civet_handy_device = None
        self.civet_handy_link = None
        self.civet_handy_lost = False
        self.owner_checks = {}
        self.tickets = set()
        self.game = self.owner = self.preset = self.name = self.start_command = None
        # The browser receives frames every 80 ms. Announce a new pattern before its first tick.
        self.meter = Metronome(preview_lead=GAME_PREVIEW_LEAD)
        self.started = 0
        self.state = None
        self.outcome_effects = deque(maxlen=4)
        self.last_ok = 0
        self.retry_at = None
        self.storage_message = None
        self.access_revoked = False
        self.media = None
        settings = store.settings()
        self.set_audio_levels(settings)
        self.handy_cloud = handy_cloud
        self.handy = handy_cloud if handy_cloud is not None else HandyPlayback(settings.handy_stroke, handy_output)
        self.handy_selected = False
        self.handy_session = False
        self.handy_reconnect = None
        self.handy_reconnect_version = 0
        self.handy_stop_commands = set()
        self.handy_wait_from = self.handy_start_at = None
        if handy_cloud is not None:
            handy_cloud.set_stroke(settings.handy_stroke)
            handy_cloud.check_clock_context = self.check_clock_context
        self.set_repost_target(settings.telegram_repost)

    def set_repost_target(self, target):
        self.repost_target = target
        self.repost_selection = token_urlsafe(16) if target else None

    def set_audio_levels(self, settings):
        self.meter.volume = settings.metronome_volume / 100
        self.media_volume = settings.media_volume

    def connect(self, auth_active=None):
        ticket = token_urlsafe(32)
        self.tickets.add(ticket)
        if auth_active is not None:
            self.owner_checks[ticket] = auth_active
        return ticket

    def active(self):
        return self.browser_run is not None or self.state is not None and self.state["phase"] != "finished"

    def repost_locked(self):
        if self.browser_run:
            return True if not self.owner else self.browser_run.locked
        return not self.active() or not self.state["actions"] or self.game.in_finale()

    def disconnect(self, ticket):
        self.tickets.discard(ticket)
        self.owner_checks.pop(ticket, None)
        if self.owner == ticket:
            if self.browser_run:
                self.owner = None
                return
            if self.civet is not None and self.civet.refill.state is not None:
                self.civet.refill.discontinuity()
                self.civet.refill.pause_owner = None
            self.owner = None
            self.handy_reconnect = None
            if self.handy_cloud is not None:
                self.handy.arm(False)
            else:
                self.handy.stop()
            if self.active():
                try:
                    if self.retry_at is None:
                        self.apply(str(uuid4()), "system_pause")
                except sqlite3.OperationalError:
                    self.storage_failure()

    def revoke(self):
        self.tickets.clear()
        self.owner_checks.clear()
        self.owner = None
        self.handy_reconnect = None
        self.handy.arm(False)
        if self.browser_run:
            self.access_revoked = True
            return
        if self.active():
            self.access_revoked = True
            self.tick()

    def handy_signal(self, ticket, signal):
        if self.handy_cloud is None or self.owner != ticket or not self.handy.armed:
            return
        kind, _, delay = (signal or '').partition(':')
        if kind == 'handy_heartbeat':
            if len(delay) <= 4 and delay.isascii() and delay.isdecimal() and int(delay) <= MAX_BROWSER_DELAY_MS:
                self.handy.heartbeat(int(delay))
        elif kind in {'handy_visible', 'handy_not_visible'}:
            self.handy_cloud.clock_ack(delay, visible=kind == 'handy_visible')
        elif signal in {'handy_audio_unavailable', 'handy_clock_unavailable', 'handy_hidden'}:
            log.info('Handy suspended: signal=%s', signal)
            self.handy.arm(False)
            if self.active() and self.retry_at is None:
                try:
                    self.apply(str(uuid4()), 'system_pause')
                except sqlite3.OperationalError:
                    self.storage_failure()

    def game_time(self, now):
        return (self.handy_wait_from if self.handy_wait_from is not None else now) - self.started

    def release_handy_wait(self, at):
        self.started += at - self.handy_wait_from
        self.handy_wait_from = self.handy_start_at = None

    def handy_connected(self):
        cloud = self.handy_cloud
        # A normal Stop/Flush can run between phases of the same armed connection.
        return cloud is not None and (cloud.armed or cloud.available)

    def can_reconnect_handy(self, ticket):
        return (self.handy_cloud is not None and self.handy_session and ticket in self.tickets
                and ticket == self.owner and self.active() and self.state['phase'] == 'paused'
                and self.retry_at is None and not self.access_revoked)

    def begin_handy_reconnect(self, ticket, game, version):
        if ticket not in self.tickets or ticket != self.owner:
            raise HTTPException(403, 'Переподключите Handy из управляющей вкладки игры')
        if not self.can_reconnect_handy(ticket) or self.game.id != game:
            raise HTTPException(409, 'Переподключение доступно на паузе сессии с Handy')
        if version != self.handy_reconnect_version:
            raise HTTPException(409, 'Состояние Handy изменилось. Повторите переподключение')
        civet_link = self.browser_civet_link(ticket)
        if civet_link is None and (self.civet_handy_lost or self.browser_civet_peer() is not None):
            raise HTTPException(409, "Восстановите поток Civet перед переподключением Handy")
        self.handy_reconnect_version += 1
        self.handy.arm(False)
        self.handy_selected = False
        self.handy_reconnect = HandyReconnect(civet_link=civet_link)
        return self.handy_reconnect

    def confirm_handy_reconnect(self, attempt, ticket):
        if (self.handy_reconnect is not attempt or not self.can_reconnect_handy(ticket)
                or attempt.civet_link is not None and attempt.civet_link != self.browser_civet_link(ticket)):
            raise HTTPException(409, 'Переподключение в этой сессии отменено')
        if not self.handy.available:
            raise HTTPException(409, 'Handy не подключён')
        if self.state['tempo_cap'] > self.handy_cloud.maximum_bpm:
            raise HTTPException(409, 'Подключённый Handy не поддерживает темп этой сессии')
        self.handy_cloud.validate_stroke(self.handy_cloud.stroke)
        attempt.connection_id = self.handy_cloud.connection_id

    def handy_status(self):
        if self.handy_cloud is None:
            return None
        if self.handy_reconnect and self.handy_reconnect.connection_id and self.handy_cloud.available:
            return 'Handy подключён. Нажмите «Продолжить».'
        if self.handy_cloud.recovering:
            return 'Восстанавливаем связь с Handy…'
        if self.handy_cloud.armed and self.state:
            if self.state['phase'] == 'paused':
                return 'Пауза сессии'
            if self.state['phase'] in Session.EDGE_PHASES:
                return 'Handy включён'
        return self.handy_cloud.message

    def sync_handy_start(self, state, now):
        cloud = self.handy_cloud
        moving = state['bpm'] and state['phase'] not in {'paused', 'question', 'rest', 'finished', 'final'}
        use_common_start = self.handy_wait_from is not None or not cloud.recovering
        if not (cloud.armed and self.owner is not None and moving and use_common_start):
            if self.handy_wait_from is not None:
                if self.handy_start_at is not None and moving:
                    self.meter.reset()
                self.release_handy_wait(now)
            return False
        if self.handy_wait_from is None:
            remaining = self.game.edge_phase_remaining()
            if remaining is not None and remaining <= POINT_INTERVAL and cloud.needs_start_before(None):
                # After a pause at the public phase boundary, resume the game first and let
                # the next phase schedule the drive. The hidden outcome must not decide the wait.
                self.meter.sync_game(self.game, state, now)
                cloud.stop()
                return True
            cutoff = self.handy_cutoff(state, self.meter.game_stop_at(self.game, state, now))
            if not cloud.needs_start_before(cutoff):
                return False
            self.handy_wait_from = now
        start_at = cloud.prepared_start
        if start_at is None:
            cloud.sync({'moving': True, 'clock': now, 'prepare': True, 'stop_at': self.handy_cutoff(state, None)})
            return True
        if start_at != self.handy_start_at:
            self.meter.sync_game(self.game, state, start_at, scheduled_start=True,
                                 replace_start=self.handy_start_at is not None)
            self.handy_start_at = start_at
        cloud.sync(self.handy_frame(state, now, preparing=True, lookahead=HORIZON) | {'start_at': start_at})
        if cloud.playing and now >= start_at:
            self.release_handy_wait(start_at)
        return True

    def clock_context(self):
        if (self.owner not in self.tickets or not self.handy_selected
                or self.access_revoked or self.civet_handy_lost):
            return None
        sensor = None
        if self.civet:
            stream = self.civet.stream
            stream.poll()
            peer = self.browser_civet_peer()
            if self.civet_browser and (self.civet_handy_link or peer):
                if not self.civet_handy_link or self.browser_civet_link(self.owner) != self.civet_handy_link:
                    return None
            elif stream.state not in {'streaming', 'disconnected'}:
                return None
            sensor = (peer, stream.state, stream.generation, stream.gaps)
        return self.owner, self.game.motion_context, sensor

    def check_clock_context(self, context):
        return self.clock_context() == context

    def handy_cutoff(self, state, cutoff):
        if self.civet_wait_since is not None and state["phase"] == "edge_ready" and state.get("civet_wait"):
            deadline = self.civet_wait_since + CIVET_HANDY_WAIT_S
            return deadline if cutoff is None else min(cutoff, deadline)
        return cutoff

    def handy_frame(self, state, now, **options):
        frame = self.meter.motion_frame(now, **options)
        if self.handy_cloud:
            frame["stop_at"] = self.handy_cutoff(state, frame.get("stop_at"))
            # Internal only. A new controller, event or Civet stream invalidates a restart.
            frame['context'] = self.clock_context()
        if state["phase"] in Session.FULL_MOTION_PHASES:
            frame["full"] = True
        return frame

    def full_bpm(self, cap):
        return self.handy_cloud.full_bpm(cap) if self.handy_cloud.armed else cap

    def browser_civet_peer(self):
        return self.civet.stream.transport.peer if self.civet_browser else None

    def browser_civet_link(self, ticket):
        peer = self.browser_civet_peer()
        if peer is None or peer.closed or peer.ticket != ticket:
            return None
        if self.active() and self.civet_handy_device not in {None, peer.device.fingerprint}:
            return None
        stream = self.civet.stream
        stream.poll()
        return (peer, stream.gaps) if stream.state == "streaming" else None

    def stop_after_civet_loss(self, now):
        if not self.civet_browser:
            return False
        attempt = self.handy_reconnect
        if attempt is not None and attempt.civet_link is not None and attempt.civet_link != self.browser_civet_link(
                self.owner):
            self.handy_reconnect = None
            self.handy_reconnect_version += 1
        if not self.handy_selected:
            return False
        if self.civet_handy_link is None:
            self.civet_handy_link = self.browser_civet_link(self.owner)
            if self.civet_handy_link is not None:
                self.civet_handy_device = self.civet_handy_link[0].device.fingerprint
            return False
        peer, gaps = self.civet_handy_link
        stream = self.civet.stream
        stream.poll()
        if (peer is self.browser_civet_peer() and not peer.closed and peer.ticket == self.owner
                and stream.gaps == gaps and stream.state in {"waiting", "streaming"}):
            return False
        self.civet_handy_link = None
        self.civet_handy_lost = True
        self.stop_handy(now)
        return True

    def service_motion(self, state):
        """Controller intent and acknowledged plan, never a measured shaft position."""
        run = self.civet.run
        if not run or run.mode != "service" or not run.with_handy:
            return None
        cloud = self.handy_cloud
        reason = None
        if self.civet_handy_lost:
            reason = "signal"
        elif cloud and cloud.faulted:
            reason = "fault"
        elif state.get("civet_fallback"):
            reason = self.civet_stop_reason
        elif state["phase"] == "finished":
            reason = "finished"
        elif not self.handy_selected or not self.handy.armed:
            reason = "disabled"
        elif state["phase"] == "paused":
            reason = "refill" if self.civet.refill.state else "paused"
        elif not state["bpm"]:
            reason = "rest" if state["phase"] == "rest" else "scheduled"
        elif cloud and cloud.recovering:
            reason = "recovery"
        effective = cloud.effective_stroke if cloud else None
        return dict(armed=self.handy.armed, requested=self.handy.stroke.model_dump(),
                    effective=effective.model_dump() if effective else None,
                    stop_reason=reason, recovering=bool(cloud and cloud.recovering),
                    stream_active=cloud.playing if cloud else self.handy.position is not None,
                    stopped=cloud.stop_confirmed if cloud else self.handy.position is None)

    def enforce_civet_wait(self, state, now, *, rearming=False):
        if (self.civet_wait_since is None or state["phase"] != "edge_ready" or not state.get("civet_wait")
                or not (self.handy_selected or rearming)):
            return state
        self.civet.stream.poll()
        lost = self.civet.stream.state != "streaming"
        if state.get("civet_fallback") or lost or now >= self.civet_wait_since + CIVET_HANDY_WAIT_S:
            self.stop_handy(now)
            if not state.get("civet_fallback"):
                self.civet_stop_reason = "signal" if lost else "wait_limit"
                return self.game.civet_fallback(at=self.game_time(now))
        return state

    def sync_civet(self, state):
        self.civet.sync(state, handy=self.handy_selected, window=self.game.edge_window,
                        edge_context=self.game.edge_context, handy_motion=self.service_motion(state))

    def sync(self, state, now):
        civet_lost = self.stop_after_civet_loss(now)
        failed = self.handy_cloud is not None and self.handy_selected and self.handy_cloud.faulted
        if failed:
            self.handy_selected = False
        if ((civet_lost or failed or self.handy_wait_from is not None and not self.handy.armed)
                and state['phase'] not in {'paused', 'finished', 'question'}):
            state = self.game.handle(str(uuid4()), 'system_pause', at=self.game_time(now))
        self.last_ok = now
        previous = self.state or {}
        if state['phase'] == 'paused' and previous.get('phase') != 'paused':
            self.handy_reconnect_version += 1
        if previous.get('id') != state['id']:
            self.outcome_effects.clear()
        cue = state.get('outcome_cue')
        if cue and (previous.get('id') != state['id'] or previous.get('outcome_cue') != cue):
            kind, count = cue
            self.outcome_effects.append(dict(id=f"{state['id']}:{kind}:{count}", kind=kind, at=now))
        if state["phase"] == "edge_ready" and state.get("civet_wait"):
            if self.civet_wait_since is None:
                self.civet_wait_since = now
            state = self.enforce_civet_wait(state, now)
        elif state["phase"] != "paused":
            self.civet_wait_since = self.civet_stop_reason = None
        self.state = state
        if self.civet is not None:
            self.sync_civet(state)
        if self.handy_cloud is not None and self.sync_handy_start(state, now):
            return state
        self.meter.sync_game(self.game, state, now)
        if self.handy.armed and self.owner is not None and self.active():
            if self.handy_cloud is not None and state['phase'] == 'paused':
                self.handy_cloud.pause()
            else:
                self.handy.sync(self.handy_frame(state, now, lookahead=HORIZON if self.handy_cloud else 0.))
        elif not self.active():
            self.handy_reconnect = None
            self.handy.arm(False)
        return state

    def storage_failure(self):
        if self.active():
            self.handy_reconnect_version += 1
            self.handy_reconnect = None
            now = perf_counter()
            if self.handy_wait_from is not None:
                self.release_handy_wait(now)
                self.last_ok = now
            self.retry_at = now + 1
            self.storage_message = "Хранилище временно недоступно. Игра приостановлена."
            self.meter.update(None,0,"paused",now)
            if self.handy_cloud and self.handy_cloud.recovering:
                self.handy_cloud.arm(False)
            else:
                self.handy.stop()
            if self.civet is not None and self.civet.run is not None and self.civet.run.mode == "service":
                self.civet.sync(dict(self.state, phase="paused", bpm=0), handy=self.handy_selected)

    def tick(self):
        if self.browser_run:
            self.browser_run.expire()
            return
        if not self.active():
            self.access_revoked = False
            return
        now = perf_counter()
        try:
            if self.handy_cloud is not None:
                self.handy_cloud.expire_recovery()
            if self.retry_at is not None:
                if now < self.retry_at:
                    return
                # Keep wall time spent waiting for SQLite out of the game.
                state = self.game.handle(str(uuid4()),"system_pause",at=self.last_ok-self.started)
                self.started += now-self.last_ok
                self.retry_at = None
                self.storage_message = "Хранилище снова доступно. Можно продолжить игру."
                self.sync(state,now)
            elif self.access_revoked:
                self.apply(str(uuid4()), "revoke_access")
                self.access_revoked = False
            elif self.stop_after_civet_loss(now):
                if self.state["phase"] not in {"paused", "question"}:
                    self.apply(str(uuid4()), "system_pause")
            elif self.civet is not None and self.civet.run is not None and self.civet.refill.state is not None:
                self.check_civet_refill()
            elif self.state["phase"] not in {"question","paused"}:
                self.sync(self.game.advance(self.game_time(now)),now)
                if self.civet is not None:
                    self.apply_civet(now)
            # A remote stop may be acknowledged after the game clock has frozen.
            if (self.state["phase"] in {"paused", "question"} and self.civet and self.civet.run
                    and self.civet.run.mode == "service" and self.civet.run.with_handy):
                self.sync_civet(self.state)
        except sqlite3.OperationalError:
            self.storage_failure()

    def stop_handy(self, now):
        self.handy_reconnect_version += 1
        self.handy_reconnect = None
        self.handy_selected = False
        self.handy.arm(False)
        if self.handy_wait_from is not None:
            if self.handy_start_at is not None:
                self.meter.reset()
            self.release_handy_wait(now)

    def refill_status(self):
        if self.civet is None or self.civet.run is None or self.civet.refill.state is None:
            return None
        self.civet.stream.poll()
        if self.handy_session and self.handy_cloud is not None and not self.handy_cloud.stop_confirmed:
            return "handy_unconfirmed" if self.handy_cloud.unconfirmed else "handy_stopping"
        if self.civet.stream.state != "streaming":
            return "lost"
        return self.civet.refill.state

    def refill_can_resume(self):
        cloud = self.handy_cloud
        return self.refill_status() == "ready" and (cloud is None or not cloud.armed or (
            cloud.available and cloud.heartbeat_received and cloud.clock() < cloud.lease_until))

    def check_civet_refill(self):
        refill = self.civet.refill
        if self.state["phase"] not in {"paused", "question"}:
            if self.apply(str(uuid4()), "system_pause")["phase"] == "paused":
                refill.pause_owner = self.owner
                self.civet_hint = None
            return
        if self.state["phase"] != "paused" or self.handy_session or self.refill_status() != "ready":
            return
        check = self.owner_checks.get(self.owner)
        if (self.owner not in self.tickets or refill.continue_owner != self.owner
                or refill.pause_owner != self.owner or (check is not None and not check())):
            return
        self.apply(str(uuid4()), "resume")

    def apply_civet(self, now):
        capture = self.civet
        waiting = self.state["phase"] == "edge_ready" and self.state.get("civet_wait") and capture.run
        # The driver already polls the transport every tick. Avoid a blocking
        # account lookup when there is no decision or fallback to authorize.
        if not capture.candidates and not waiting:
            return
        check = self.owner_checks.get(self.owner)
        if self.owner not in self.tickets or (check is not None and not check()):
            capture.candidates.clear()
            return
        status = capture.stream.status()
        while capture.candidates:
            candidate = capture.candidates.popleft()
            profile = capture.profiles.get(candidate["purpose"], {})
            if (self.state["phase"] != candidate["phase"] or self.game.edge_window != candidate["window"]
                    or status["state"] != "streaming" or status["generation"] != candidate["generation"]
                    or perf_counter_ns()-candidate["received_ns"] >= 500_000_000
                    or profile.get("id") != candidate["profile_revision"] or self.handy_wait_from is not None):
                capture.result(candidate,"rejected")
                continue
            if (not capture.allowed(candidate["purpose"],handy=self.handy_selected,context=self.game.edge_context)
                    or status["baseline_matches"] is not True):
                self.civet_hint = {"at":now,"purpose":candidate["purpose"]}
                capture.result(candidate,"prompt")
                continue
            if candidate["purpose"] == "early":
                self.stop_handy(now)
                self.apply("civet:"+candidate["id"],"system_pause")
                capture.result(candidate,"accepted")
                break
            state = self.game.civet_edge(candidate["id"], candidate["window"], at=self.game_time(now))
            capture.result(candidate,"accepted" if state["phase"] == "edge_hold" else "rejected")
            self.sync(state,now)

    def apply(self, key, action, *, input_clock=None, rearm_handy=False):
        now = perf_counter()
        received_ns = round(now * 1_000_000_000)
        # A manual confirmation can arrive between the deadline and the next tick.
        if (self.civet_wait_since is not None and self.state["phase"] == "edge_ready"
                and action not in {"stop_session", "revoke_access"} and self.stop_after_civet_loss(now)):
            return self.sync(self.game.handle(str(uuid4()), "system_pause", at=self.game_time(now)), now)
        guarded = self.enforce_civet_wait(self.state, now)
        if guarded is not self.state:
            self.sync(guarded, now)
        refill_resume = (action == "resume" and self.civet is not None and self.civet.run is not None
                         and self.civet.refill.state is not None)
        state = self.game.handle(key,action,at=self.game_time(now),input_clock=input_clock,
                                 received_ns=received_ns)
        if refill_resume and state["phase"] not in {"paused", "finished"}:
            # Receiving and committing the game command may cross the stream freshness deadline.
            if not self.refill_can_resume():
                state = self.game.handle(str(uuid4()), "system_pause", at=self.game_time(now))
            else:
                self.civet.finish_refill()
        if rearm_handy and state["phase"] not in {"paused", "finished"} and (
                self.civet_handy_lost or self.browser_civet_peer() is not None):
            link = self.browser_civet_link(self.owner)
            attempt = self.handy_reconnect
            if (link is None or attempt is None or attempt.civet_link != link):
                state = self.game.handle(str(uuid4()), "system_pause", at=self.game_time(now))
            else:
                self.civet_handy_link = link
                self.civet_handy_device = link[0].device.fingerprint
                self.civet_handy_lost = False
        if rearm_handy:
            state = self.enforce_civet_wait(state, now, rearming=True)
        if rearm_handy and state['phase'] not in {'paused', 'finished'} and not state.get("civet_fallback"):
            self.handy.arm(True, auto_reconnect=True)
            self.handy_selected = True
            self.handy_reconnect = None
            state = self.game.public_state()
        return self.sync(state,now)

    def finish(self, game):
        if self.browser_run:
            raise HTTPException(409, "Завершите игру в управляющей вкладке или дождитесь истечения её доступа")
        if not self.active() or self.game.id != game:
            raise HTTPException(409, "Сессия уже завершилась или сменилась")
        if self.retry_at is not None:
            raise HTTPException(503, self.storage_message)
        return self.apply(str(uuid4()), "stop_session")

    def validate_handy_selection(self, cmd):
        cloud = self.handy_cloud
        if cmd.handy_stroke != cloud.stroke:
            raise HTTPException(409, 'Границы Handy изменились. Обновите страницу перед стартом')
        if cmd.handy_connection != cloud.connection_id:
            raise HTTPException(409, 'Подключение Handy изменилось. Обновите страницу перед стартом')
        try:
            cloud.validate_stroke(cloud.stroke)
        except HandyCloudError as exc:
            raise HTTPException(422, str(exc)) from None

    def command(self, cmd, *, rng=None, game_id=None):
        if self.browser_run:
            raise HTTPException(409, "Игра уже запущена в браузере")
        if cmd.ticket not in self.tickets:
            raise HTTPException(403,"Соединение устарело")
        if self.access_revoked:
            raise HTTPException(409, "Предыдущая сессия завершается")
        if self.retry_at is not None and cmd.action != "handy_stop":
            raise HTTPException(503,self.storage_message)
        if cmd.action == "play":
            if self.start_command == (cmd.ticket,cmd.command_id):
                return self.state
            if self.active():
                raise HTTPException(409,"Уже идёт сессия")
            if self.civet is not None and self.civet.zeroing:
                raise HTTPException(409,"Дождитесь завершения сброса нуля Civet")
            peer = self.browser_civet_peer()
            if peer is not None and peer.ticket != cmd.ticket:
                raise HTTPException(409, "Civet подключён в другой вкладке")
            if cmd.civet_browser_link is not None and (
                    peer is None or peer.closed or peer.binding(self.civet.stream.gaps) != cmd.civet_browser_link):
                raise HTTPException(409, "Подключение Civet изменилось. Проверьте датчик и повторите старт")
            civet_link = self.browser_civet_link(cmd.ticket) if cmd.handy else None
            if peer is not None and cmd.handy and civet_link is None:
                raise HTTPException(409, "Дождитесь свежих данных Civet или отключите датчик")
            if cmd.handy and not self.handy.available:
                raise HTTPException(409, "Handy не подключён")
            try:
                preset, revision, cap = self.store.play_config(cmd.preset)
            except KeyError:
                raise HTTPException(404,"Генератор не найден")
            if cmd.handy and self.handy_cloud is not None:
                self.validate_handy_selection(cmd)
                cap = min(cap, self.handy_cloud.maximum_bpm)
            recording = self.civet is not None and self.store.settings().civet_recording
            if cmd.civet_mode == "service" and (not recording or self.civet.stream.state not in CONNECTED):
                raise HTTPException(409, "Для сервисной сессии подключите Civet и включите запись")
            self.meter.reset()
            self.game = Session.start(preset,rng=rng,game_id=game_id,store=self.store,max_bpm=cap,preset_id=cmd.preset,revision=revision,
                                      civet_mode=cmd.civet_mode,
                                      full_bpm=self.full_bpm if cmd.handy and self.handy_cloud else None)
            self.started = perf_counter()
            if self.civet is not None:
                parameters = {"preset": preset.model_dump(mode="json", exclude={"name", "description", "media"}),
                              "revision": revision, "max_bpm": cap}
                use = cmd.civet_use
                if use == "auto" and self.civet.stream.state not in CONNECTED:
                    use = "prompt"
                if cmd.civet_mode == "service" and cmd.handy:
                    parameters["civet_handy_wait_s"] = CIVET_HANDY_WAIT_S
                self.civet.begin(self.game.id, cmd.civet_mode, perf_counter_ns(),
                                 parameters=parameters,
                                 enabled=recording, blind=cmd.civet_blind and cmd.civet_mode == "service",
                                 use=use, with_handy=cmd.handy)
                self.game.use_civet_wait(cmd.civet_mode == "service" or self.civet.allowed("edge",handy=cmd.handy))
                self.game.on_transition = self.civet.transition
                self.civet_wait_since = self.civet_hint = None
                self.civet_refill_commands.clear()
            self.storage_message = None
            self.preset, self.name, self.owner = cmd.preset, preset.name, cmd.ticket
            self.media = preset.media
            self.start_command = (cmd.ticket,cmd.command_id)
            self.handy_session = cmd.handy
            self.civet_handy_link = civet_link
            self.civet_handy_device = civet_link[0].device.fingerprint if civet_link else None
            self.civet_handy_lost = False
            self.handy_stop_commands.clear()
            self.handy_selected = cmd.handy
            if self.handy_cloud is not None:
                self.handy_cloud.arm(cmd.handy, auto_reconnect=True)
            else:
                self.handy.arm(cmd.handy)
            return self.sync(self.game.public_state(),self.started)
        if not self.game or self.game.id != cmd.game:
            raise HTTPException(409,"Сессия сменилась")
        if cmd.action == "claim":
            if not self.active() or self.owner not in (None,cmd.ticket):
                raise HTTPException(403,"Управление в другой вкладке")
            self.owner = cmd.ticket
            return self.state
        if cmd.ticket != self.owner:
            raise HTTPException(403,"Доступен только просмотр")
        if self.handy_cloud and self.handy_cloud.clock_guard and cmd.action in {
                'E', 'R', 'O', 'confirm_edge', 'confirm_full', 'confirm_ruin_active', 'confirm_lube'}:
            self.handy_cloud.cancel_clock_restart()
        refill_status = self.refill_status()
        if cmd.action == "civet_refill_done":
            if cmd.command_id in self.civet_refill_commands:
                return self.state
            if self.state["phase"] != "paused" or refill_status != "pump":
                raise HTTPException(409, "Дождитесь остановки игры и восстановления связи")
            self.civet.refill.confirmed(cmd.ticket)
            self.civet_refill_commands.add(cmd.command_id)
            return self.state
        if refill_status is not None:
            if cmd.action == "pause":
                self.civet.refill.pause_owner = None
            if cmd.action == "resume":
                if self.state["phase"] != "paused" or refill_status != "ready":
                    raise HTTPException(409, "Дождитесь стабильного давления Civet")
                if not self.refill_can_resume():
                    raise HTTPException(409, "Проверьте связь с Handy перед продолжением")
        if cmd.action == "civet_false_edge":
            if self.civet is None or not self.active() or not cmd.civet_candidate:
                raise HTTPException(409,"Нет автоподтверждения Civet")
            try:
                self.civet.false_edge(cmd.civet_candidate)
            except ValueError as exc:
                raise HTTPException(409,str(exc)) from exc
            return self.state
        if cmd.action == "handy_stop":
            if cmd.command_id in self.handy_stop_commands:
                return self.state
            self.handy_stop_commands.add(cmd.command_id)
            waiting = self.handy_wait_from is not None
            now = perf_counter()
            self.stop_handy(now)
            if not waiting:
                return self.state
            return self.sync(self.state, now)
        if cmd.action == "shown":
            if not self.active():
                raise HTTPException(409,"Сессия завершена")
            now = perf_counter()
            return self.sync(self.game.media_shown(cmd.command_id, at=self.game_time(now)),now)
        if cmd.action == "volume":
            if cmd.level is None:
                raise HTTPException(422,"Укажите громкость")
            self.set_audio_levels(self.store.settings(SettingsInput(metronome_volume=cmd.level)))
            return self.state
        if self.handy_wait_from is not None and cmd.action in {
                'E', 'R', 'O', 'confirm_edge', 'confirm_full', 'confirm_ruin_active', 'confirm_lube'}:
            raise HTTPException(409, 'Дождитесь общего старта Handy и метронома')
        was_paused = self.state['phase'] == 'paused'
        rearm_handy = False
        if cmd.action == "resume" and cmd.civet_browser_link is not None:
            link = self.browser_civet_link(cmd.ticket)
            if link is None or cmd.civet_browser_link != link[0].binding(link[1]):
                raise HTTPException(409, "Поток Civet изменился. Проверьте подключение и повторите продолжение")
        if cmd.action == 'resume' and self.handy_cloud is not None:
            attempt = self.handy_reconnect
            if was_paused and (attempt or cmd.handy):
                if not (attempt and attempt.connection_id and cmd.handy and self.handy.available
                        and cmd.handy_connection == attempt.connection_id):
                    raise HTTPException(409, 'Проверьте подключение Handy перед продолжением')
                if attempt.civet_link is not None or self.civet_handy_lost or self.browser_civet_peer() is not None:
                    link = self.browser_civet_link(cmd.ticket)
                    if link is None or link != attempt.civet_link or cmd.civet_browser_link != link[0].binding(link[1]):
                        raise HTTPException(409, "Поток Civet изменился. Переподключите Handy перед продолжением")
                rearm_handy = True
            if self.handy_cloud.armed or rearm_handy:
                self.validate_handy_selection(cmd)
        input_clock = cmd.input_clock.model_dump() if cmd.input_clock is not None else None
        result = self.apply(cmd.command_id,cmd.action,input_clock=input_clock,rearm_handy=rearm_handy)
        if cmd.action == 'resume' and was_paused and result['phase'] != 'paused' and not self.handy.armed:
            self.handy_selected = False
        self.storage_message = None
        return result

    def view(self,ticket):
        if self.browser_run:
            return self.browser_run.view()
        state = self.state
        now = perf_counter()
        handy_waiting = self.handy_wait_from is not None
        # Ordinary and preparatory Edges share the same preview until their outcome is known.
        beat = self.meter.frame(now, hide_cutoff=bool(state and state["phase"] in Session.EDGE_PHASES))
        if handy_waiting and not self.handy_cloud.playing:
            beat = dict(position=0, bpm=0, mask=[], moving=False)
        if "stop_in" in beat:
            cutoff = round(beat["clock"] + beat["stop_in"] - beat.get("delay", 0.), 6)
            beat["ticks"] = [tick for tick in beat["ticks"] if tick[1] < cutoff]
        if self.retry_at is not None:
            state = dict(state, phase="paused", bpm=0, actions=[])
        elif state and state["bpm"] and beat["mask"]:
            state = dict(state, bpm=beat["bpm"], pattern=beat["pattern"])
        settings = self.media.model_dump(mode="json", exclude={"sources"}) if self.media else {}
        settings["telegram"] = bool(self.media and any(s.startswith("tg:") for s in self.media.sources))
        civet_link = self.browser_civet_link(ticket)
        peer = self.browser_civet_peer()
        uplink = peer.uplink(now, self.civet) if peer and peer.ticket == ticket else None
        handy_status = self.handy_status() if self.owner == ticket else None
        can_reconnect = self.can_reconnect_handy(ticket)
        reconnect = self.handy_reconnect if can_reconnect else None
        reach = None
        motion = None
        if handy_status is not None and self.retry_at is None:
            remaining = self.game.edge_phase_remaining() if self.game else None
            # The visual preview ends at the same public phase boundary for every hidden outcome.
            boundary = self.last_ok + remaining if remaining is not None else None
            motion = self.handy_cloud.motion_view(now, preview_until=boundary)
            if state and state['phase'] in Session.EDGE_PHASES and self.handy_cloud.armed:
                reach = self.handy_cloud.effective_stroke if motion is not None else None
            else:
                reach = self.handy_cloud.effective_stroke
        effects = [cue for cue in self.outcome_effects if now - cue['at'] < 1.15] if self.owner == ticket else []
        manual_motion = []
        if self.owner == ticket and not self.handy_selected and beat['moving'] and self.retry_at is None:
            # Keep the far boundary of the last slot for drawing, separately from audible ticks.
            slots = self.meter.motion_frame(now, preparing=True, lookahead=HORIZON,
                                           include_before_resume=True).get('ticks', [])
            start = max(0, bisect_right(slots, now, key=lambda tick: tick[1]) - 1)
            end = bisect_right(slots, now + HORIZON, key=lambda tick: tick[1]) + 1
            manual_motion = slots[start:end]
        return dict(state=state, beat=beat, preset=self.preset, media_settings=settings,
                    browser_available=self.browser_available,
                    name=self.name, control=self.owner == ticket, available=self.owner is None,
                    civet_available=self.civet is not None,
                    civet_browser=self.civet_browser,
                    civet_uplink=uplink,
                    civet_browser_link=civet_link[0].binding(civet_link[1]) if civet_link else None,
                    civet_handy_lost=self.civet_handy_lost and self.owner == ticket,
                    civet_refill=self.refill_status() if self.owner == ticket else None,
                    civet_refill_handy=self.handy_session,
                    civet_motion=(self.civet.motion() if self.civet is not None and self.owner == ticket else None),
                    civet_blind=bool(self.civet and self.civet.run and self.civet.run.blind),
                    civet_markers=bool(state and state["phase"] != "finished" and self.owner == ticket
                                       and self.civet and self.civet.run and self.civet.run.mode == "service"
                                       and self.civet.enabled and not self.civet.run.blind),
                    civet_auto_id=(self.civet.last_automatic if self.civet and self.civet.enabled
                                   and self.civet.last_automatic not in self.civet.false_marks
                                   and self.owner == ticket else None),
                    civet_hint=(self.civet_hint["purpose"] if self.civet_hint and self.owner == ticket
                                and now-self.civet_hint["at"] < 2 else None),
                    handy_armed=self.handy.armed and self.owner == ticket,
                    handy_clock_challenge=(self.handy_cloud.clock_challenge
                                           if self.handy_cloud and self.owner == ticket else None),
                    handy_reconnect_version=self.handy_reconnect_version if can_reconnect else None,
                    handy_reconnect_pending=bool(reconnect and reconnect.connection_id is None),
                    handy_resume_ready=bool(reconnect and reconnect.connection_id),
                    handy_selected=self.handy_selected,
                    handy_status=handy_status,
                    handy_model=(self.handy_cloud.device_version[1] if self.handy_cloud is not None
                                 and self.handy_cloud.device_version and self.owner == ticket else None),
                    handy_effective_stroke=reach.model_dump() if reach is not None else None,
                    handy_motion=motion, manual_motion=manual_motion, outcome_effects=effects, visual_clock=now,
                    handy_waiting=handy_waiting,
                    repost_target=(self.repost_target.model_dump() | {"selection": self.repost_selection}
                                   if self.repost_target and self.owner == ticket
                                   else None),
                    repost_locked=self.repost_locked(),
                    volume=round(self.meter.volume*100),
                    media_volume=self.media_volume,
                    storage_message=self.storage_message)
