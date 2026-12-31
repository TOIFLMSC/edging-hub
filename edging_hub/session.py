"""Deterministic, server-owned session. Times supplied by the driver are seconds since Play."""
import math
from copy import deepcopy
from dataclasses import dataclass, field
from random import Random
from threading import RLock
from uuid import uuid4

from .audio import GAME_PREVIEW_LEAD, Metronome
from .dialogue import chance, select_line
from .presets import DEFAULT_PATTERN_SECONDS, TEMPORARY_PATTERNS, Preset
from .schedule import EVENTS, draw_plan, interval_at, key_probability
from .store import Store


def zero_counts():
    return dict.fromkeys(EVENTS, 0)


@dataclass
class PenaltyRun:
    patterns: int
    bonus: str | None
    deadline: float | None = None
    finished: bool = False


@dataclass
class State:
    wall: float = 0
    time: float = 0
    phase: str = "warmup"
    paused: bool = False
    boundary: float = 0
    phase_started: float = 0
    next_task: float = 0
    counts: dict = field(default_factory=zero_counts)
    available: dict = field(default_factory=zero_counts)
    incidental_edges: int = 0
    event: str | None = None
    source: str = "automatic"
    event_duration: int = 0
    edge_started: float = 0
    hold_started: float = 0
    edge_outcome: str | None = None
    finale_step: int = -1
    confirmed_full_bpm: int = 0
    edge_confirmation: str = "automatic"
    edge_auto_confirm: bool = True
    edge_window: int = 0
    civet_fallback: bool = False
    ruin_started: float = 0
    controls_locked_until: float = 0
    rest_event: str | None = None
    pattern: str = "steady"
    base_bpm: int = 0
    tempo: int = 0
    temporary_until: float | None = None
    temporary_dialogue_at: float | None = None
    cluster_planned_at: float | None = None
    temporary_step_at: float | None = None
    light_durations: list[int] = field(default_factory=list)
    random_tempos: tuple[int, int] | None = None
    lube_due: float = 0
    speed_up_at: float | None = None
    acceleration_step: int = 0
    acceleration_period: float = 0
    last_auto: float | None = None
    reason: str | None = None
    penalty: PenaltyRun | None = None
    dialogue: dict | None = None
    dialogue_sequence: int = 0
    dialogue_until: float = 0
    outcome_cue: tuple[str, int] | None = None


class Session:
    KEYS = {"E": "edge", "R": "ruin", "O": "full"}
    EDGE_PHASES = {"countdown", "edge_ready", "edge_hold"}
    RUIN_FINAL_REST_SECONDS = 8
    RUIN_RECOVERY_SECONDS = 10
    MANUAL_RUIN_INTRO_SECONDS = 12
    MANUAL_RUIN_LOCK_SECONDS = 10
    FULL_COOLDOWN = ((5, 50), (6, 25), (5, 5))
    FULL_MOTION_PHASES = frozenset({"full_active", "full_cooldown"})
    ACCELERATION_STEPS = 20
    ESTIMATE_CONFIRM_SECONDS = 10

    @classmethod
    def start_saved(cls, store: Store, key: str, rng=None):
        preset, revision, max_bpm = store.play_config(key)
        return cls.start(preset, rng, store=store, max_bpm=max_bpm, preset_id=key, revision=revision)

    @classmethod
    def start(cls, preset: Preset, rng: Random | None = None, *, store: Store, max_bpm=160,
              preset_id=None, revision=None, full_bpm=None, civet_mode="battle", game_id=None):
        return cls(preset, rng or Random(), store, max_bpm, preset_id, revision,
                   full_bpm=full_bpm, civet_mode=civet_mode, game_id=game_id)

    @classmethod
    def duration_sample(cls, preset, rng, max_bpm):
        """Simulate a scheduled run without persistence or unscheduled player actions."""
        run = cls(preset, rng, None, max_bpm, None, None)
        confirm = cls.ESTIMATE_CONFIRM_SECONDS
        replies = {"edge_ready": ("confirm_edge", confirm), "ruin_active": ("confirm_ruin_active", confirm),
                   "full_active": ("confirm_full", confirm), "lube": ("confirm_lube", 4)}
        # Only Cluster Strokes uses the audio timeline to determine the duration of a task.
        meter = Metronome(preview_lead=GAME_PREVIEW_LEAD) if "cluster" in run._temporary_patterns else None
        for _ in range(1800):
            phase = run._s.phase
            if phase == "finished":
                return run._s.time
            if meter is not None:
                meter.sync_game(run, run.public_state(), run._s.time)
            due = run._due()
            if math.isinf(due):
                reply = replies.get(phase)
                if reply is None:
                    return None
                action, delay = reply
                run._advance_to(run._s.time + delay)
                run._command(action)
            else:
                run._advance_to(max(run._s.time, due))
        return None

    def __init__(self, preset, rng, store, max_bpm, preset_id, revision, *, full_bpm=None, civet_mode="battle", game_id=None):
        self.id = game_id or str(uuid4())
        self._preset = Preset.model_validate(preset.model_dump())
        self._rng, self._store = rng, store
        self._final, self._targets, self._nominal = draw_plan(self._preset, rng)
        self._cap = max(1, max_bpm * preset.tempo_percent // 100)
        self._full_bpm = full_bpm
        self._standard_bounds = tuple(min(bpm, self._cap) for bpm in preset.standard_bpm)
        weights = preset.stroking.weights
        self._temporary_patterns = [pattern for pattern in sorted(preset.patterns & TEMPORARY_PATTERNS)
                                    if weights.get(pattern, 100)]
        self._opening = preset.warmup_seconds if preset.warmup_enabled else 0
        initial = self._standard_bounds[0]
        self._s = State(tempo=initial, base_bpm=initial, edge_auto_confirm=self._preset.edge.auto_confirm)
        self._lock = RLock()
        self._events = []
        self.on_transition = None
        self._civet_wait = False
        self._log("started")
        if self._opening:
            self._begin_phase("warmup", self._opening)
            self._log("warmup", bpm=initial, seconds=self._opening)
        else:
            self._start_standard()
        self._say("opening", "Warm up" if self._opening else "Introduction")
        if store is not None:
            plan = dict(preset=self._preset.model_dump(mode="json"), preset_id=preset_id,
                        revision=revision, max_bpm=max_bpm, targets=self._targets,
                        nominal=self._nominal, final=self._final, civet_mode=civet_mode)
            store.record_game(self.id, self.public_state(), self._events, plan=plan)
            self._events.clear()

    def _log(self, kind, **info):
        if self._store is not None:
            self._events.append(dict(time=self._s.time, kind=kind, **info))

    def _say(self, trigger, *groups):
        if self._store is None:
            return
        s = self._s
        s.dialogue_sequence += 1
        line = select_line(self.id, s.dialogue_sequence, (s.dialogue or {}).get("id"), trigger, *groups)
        s.dialogue, s.dialogue_until = line, s.time + 6
        self._log("dialogue", **line)

    def _dialogue_chance(self, label, probability):
        s = self._s
        return self._store is not None and chance(self.id, s.time, label, probability)

    def _begin_phase(self, phase, seconds):
        s = self._s
        s.phase, s.phase_started, s.boundary = phase, s.time, s.time + seconds
        s.dialogue_until = s.time

    def _remaining(self, event):
        credited = self._s.counts[event]
        if event == "edge":
            credited -= self._s.incidental_edges
        return max(0, self._targets[event] - int(event == self._final) - credited)

    def _interval(self, bounds):
        return interval_at(bounds, self._s.time, self._nominal, self._rng)

    def _next_task(self):
        seconds = self._interval(self._preset.interval)
        self._s.next_task = self._s.time + seconds
        self._log("interval", seconds=seconds, due=self._s.next_task)

    def _standard_bpm(self, previous):
        bpm = self._rng.randint(*self._standard_bounds)
        if previous == "key":
            return min(bpm, self._rng.randint(*self._standard_bounds))
        if previous == "temporary":
            return max(bpm, self._rng.randint(*self._standard_bounds))
        return bpm

    def _start_standard(self, previous=None, *, bpm=None):
        s = self._s
        resuming_ticks = s.phase in {"rest", "lube"}
        s.phase, s.pattern, s.temporary_until = "play", "steady", None
        s.dialogue_until = s.time
        s.temporary_dialogue_at = None
        s.temporary_step_at, s.light_durations, s.random_tempos = None, [], None
        s.base_bpm = s.tempo = self._standard_bpm(previous) if bpm is None else bpm
        s.speed_up_at = None
        self._log("standard_started", bpm=s.tempo, previous=previous)
        self._next_task()
        if resuming_ticks:
            self._say("tempo_start", "Stroke tempo start")

    def _start_temporary(self, source="automatic"):
        s, config = self._s, self._preset.stroking
        s.temporary_step_at, s.light_durations, s.random_tempos = None, [], None
        s.cluster_planned_at = None
        options = self._temporary_patterns
        pattern = (self._rng.choice(options) if not config.weights else
                   self._rng.choices(options, weights=[config.weights.get(key, 100) for key in options], k=1)[0])
        rendered, name = pattern, None
        bpm = s.base_bpm
        if pattern == "cluster":
            sets = self._rng.randint(*config.cluster_sets)
            reps = self._rng.randint(*config.cluster_reps)
            rendered = "cluster:" + "1" * reps + "000"
            bpm = self._cap
            seconds = 60 * (sets * (reps + 3) - 3) / bpm
            s.cluster_planned_at = s.time
        elif pattern == "red_green":
            s.light_durations = [self._rng.randint(*bounds) for _ in range(self._rng.randint(*config.light_cycles))
                                 for bounds in (config.red_seconds, config.green_seconds)]
            seconds = sum(s.light_durations)
            s.temporary_step_at = s.time + s.light_durations.pop(0)
            rendered, bpm = "red_light", self._cap
        else:
            seconds = self._rng.randint(*self._preset.pattern_seconds.get(pattern, DEFAULT_PATTERN_SECONDS))
            if pattern == "random":
                low = self._rng.randint(max(1, round(bpm * .35)), max(1, round(bpm * .60)))
                high = self._rng.randint(max(bpm, round(self._cap * .55)), self._cap)
                s.random_tempos, s.temporary_step_at = (low, high), s.time + 2
                bpm = high
            elif pattern == "custom":
                custom = self._rng.choice(config.custom)
                rendered, name = "custom:" + custom.beats, custom.name
        s.temporary_until = s.time + seconds
        s.temporary_dialogue_at = (s.time + seconds / 2
                                   if seconds >= 10 and self._dialogue_chance("mid_pattern", .25) else None)
        self._pattern(rendered, bpm, seconds)
        if source == "penalty":
            self._log("pattern", source=source, pattern=pattern, seconds=seconds, bpm=self._bpm(), name=name)
        else:
            self._log("temporary_started", pattern=pattern, seconds=seconds, bpm=self._bpm(), name=name)
        if pattern == "tempo" and s.tempo != s.base_bpm:
            direction = "faster" if s.tempo > s.base_bpm else "slower"
            degree = "little " if abs(s.tempo - s.base_bpm) <= max(5, s.base_bpm * .15) else ""
            self._say("tempo_change", f"Stroke tempo {degree}{direction}")
        elif self._dialogue_chance("temporary", .40):
            group = {"double": "Stroke double speed", "teasing": "Teasing strokes",
                     "acceleration": "Stroke acceleration", "cluster": "Cluster strokes",
                     "red_green": "Stroke red-light green-light"}.get(pattern, "Frustrating")
            self._say("temporary", group)

    def _pattern(self, pattern, base, seconds):
        s = self._s
        s.pattern = pattern
        factor = {"double": 2, "triple": 3, "relaxed": .5, "teasing": .4}.get(pattern, 1)
        s.tempo = min(self._cap, max(1, int(base * factor)))
        if pattern == "tempo":
            progress = min(1., s.time / self._nominal)
            spread = round(self._preset.stroking.tempo_deviation * (self._cap - s.tempo) / 100)
            if spread:
                s.tempo += self._rng.randint(-(min(s.tempo - 1, spread) // 2), spread)
                s.tempo = min(self._cap, round(s.tempo + spread * progress * .25))
        s.speed_up_at = None
        if pattern == "acceleration":
            s.tempo = max(1, round(self._cap / self.ACCELERATION_STEPS))
            s.acceleration_step = 1
            s.acceleration_period = seconds / self.ACCELERATION_STEPS
            s.speed_up_at = s.time + s.acceleration_period

    def _tempo_ramp(self):
        s = self._s
        if s.phase == "countdown":
            return s.edge_started, min(3, s.boundary - s.edge_started), s.tempo, self._cap
        if s.phase == "edge_hold":
            return s.hold_started, max(1, s.event_duration), max(1, self._cap * .8), max(1, self._cap * .4)
        if s.phase == "ruin_recovery":
            initial = max(1, min(s.tempo, self._cap // 20))
            return s.phase_started, self.RUIN_RECOVERY_SECONDS, initial, s.tempo
        return None

    def audio_ramp(self):
        with self._lock:
            return None if self._s.paused else self._tempo_ramp()

    def _bpm(self):
        s = self._s
        if s.phase == "edge_ready" and s.civet_fallback:
            return 0
        if (s.paused or s.phase in {"rest", "question", "finished", "final", "ruin_manual", "ruin_final_rest", "lube"}
                or s.phase == "play" and s.pattern == "red_light"):
            return 0
        ramp = self._tempo_ramp()
        if ramp:
            starts, seconds, initial, target = ramp
            progress = min(1, (s.time - starts) / seconds) if seconds else 1
            return round(initial + (target - initial) * progress)
        if s.phase == "full_active":
            return self._full_bpm(self._cap) if self._full_bpm else self._cap
        if s.phase == "full_cooldown":
            return max(1, s.confirmed_full_bpm * self.FULL_COOLDOWN[s.finale_step][1] // 100)
        if s.phase in {"edge_ready", "ruin_active"}:
            return self._cap
        return s.tempo

    def _actions(self):
        s = self._s
        if s.phase in {"question", "finished"}:
            return []
        if s.paused:
            return ["resume"]
        if s.source == "final":
            return ["pause"]
        if s.time < s.controls_locked_until or s.phase == "ruin_manual":
            return []
        if (s.phase in self.EDGE_PHASES | {"warmup", "play", "ruin_recovery", "ruin_active"}
                or (s.phase == "rest" and s.rest_event == "ruin")):
            actions = ["pause", *self.KEYS]
            if s.phase == "edge_hold":
                actions.remove("E")
            return actions
        return ["pause"]

    def _edge_confirm_allowed(self):
        s = self._s
        return not s.paused and s.phase == "edge_ready" and (s.source == "final" or "E" in self._actions())

    def _full_confirm_allowed(self):
        s = self._s
        return s.phase == "full_active" and not s.paused

    def public_state(self):
        with self._lock:
            s = self._s
            view = dict(id=self.id, elapsed=s.time, phase="paused" if s.paused else s.phase,
                        pattern=s.pattern, bpm=self._bpm(), tempo_cap=self._cap, counts=s.counts.copy(),
                        actions=self._actions(), hide_event_counts=self._preset.hide_event_counts)
            if s.phase == "warmup":
                view["pattern"] = "warmup"
            if s.phase in self.EDGE_PHASES:
                view["pattern"] = "edge_hold" if s.phase == "edge_hold" else "edge_approach"
            if s.phase == "edge_ready":
                view["edge_confirm_allowed"] = self._edge_confirm_allowed()
                view["auto_confirm"] = s.edge_auto_confirm and not self.civet_wait
                if self.civet_wait:
                    view["civet_wait"] = True
                if s.civet_fallback:
                    view["civet_fallback"] = True
            if s.phase == "full_active":
                view["full_confirm_allowed"] = self._full_confirm_allowed()
            if s.phase in {"full_active", "full_cooldown", "ruin_recovery", "ruin_active"}:
                view["pattern"] = "steady"
            task_phases = self.EDGE_PHASES | {
                "final", "full_active", "full_cooldown", "ruin_active", "ruin_manual", "ruin_final_rest", "lube"}
            if s.phase in (task_phases - {"final", "full_cooldown"}) | {"rest"} and math.isfinite(s.boundary):
                view["seconds_left"] = max(0, math.ceil(s.boundary - s.time))
            if s.phase in task_phases and s.event is not None:
                view["event"] = s.event
            if s.phase in task_phases or s.phase == "rest":
                task = {"phase": s.phase}
                if s.event is not None:
                    task["event"] = s.event
                if s.phase != "full_cooldown" and math.isfinite(s.boundary):
                    task.update(duration=max(0., s.boundary - s.phase_started), remaining=max(0., s.boundary - s.time))
                view["task"] = task
            if s.phase == "question":
                view["question"] = "Продолжить игру?"
            if s.dialogue and not s.paused and s.phase not in {"edge_ready", "question", "finished"}:
                if s.time < s.dialogue_until:
                    view["dialogue"] = s.dialogue.copy()
            if s.outcome_cue:
                view['outcome_cue'] = s.outcome_cue
            if s.penalty and s.penalty.deadline is not None and not s.penalty.finished:
                view["penalty"] = True
            if s.reason:
                view["reason"] = s.reason
                if s.reason == "completed":
                    view["final"] = self._final
            return view

    def advance(self, game_time):
        return self._transition(game_time)

    def in_finale(self):
        with self._lock:
            return self._s.source == "final" and self._s.phase not in self.EDGE_PHASES

    def edge_phase_remaining(self):
        with self._lock:
            s = self._s
            if s.phase in self.EDGE_PHASES and math.isfinite(s.boundary):
                return max(0., s.boundary - s.time)
            return None

    def audio_time_remaining(self):
        with self._lock:
            s = self._s
            if s.phase == "play" and s.pattern == "green_light":
                return max(0., s.temporary_step_at - s.time) if s.light_durations else None
            if s.phase == "edge_ready":
                if s.source == "final" and self._final == "denial" and math.isfinite(s.boundary):
                    return max(0., s.boundary - s.time + s.event_duration)
                return None
            if s.phase == "edge_hold" and (s.edge_outcome in {"full", "ruin"}):
                return None
            if s.phase == "full_cooldown":
                tail = sum(seconds for seconds, _ in self.FULL_COOLDOWN[s.finale_step + 1:])
                return max(0., s.boundary - s.time + tail)
            return max(0., s.boundary - s.time)

    def align_cluster(self, first_beat):
        with self._lock:
            s = self._s
            if s.cluster_planned_at is not None and s.temporary_until is not None:
                delay = max(0., first_beat - s.cluster_planned_at)
                s.temporary_until += delay
                if s.temporary_dialogue_at is not None:
                    s.temporary_dialogue_at += delay
                s.cluster_planned_at = None

    def media_shown(self, command_id, *, at):
        return self._transition(at, "media:"+command_id, "shown")

    def handle(self, command_id, action, *, at=None, repeat=False, input_clock=None, received_ns=None):
        if not isinstance(command_id, str) or not command_id:
            raise ValueError("Команде нужен ID")
        if action not in {*self.KEYS, "pause", "resume", "continue", "end", "wait_for_e", "enable_edge_timer", "confirm_edge",
                          "confirm_full", "confirm_ruin_active", "confirm_lube", "stop_session", "revoke_access",
                          "system_pause"}:
            raise ValueError("Неизвестная команда")
        return self._transition(at, command_id, action, repeat, input_clock, received_ns)

    @property
    def edge_window(self):
        return self._s.edge_window

    @property
    def motion_context(self):
        """Private event identity, stable across tempo ramps but not phase changes."""
        s = self._s
        return (self.id, s.phase, s.phase_started, s.edge_window, s.next_task, s.temporary_until, s.pattern)

    def use_civet_wait(self, enabled):
        self._civet_wait = bool(enabled)

    @property
    def civet_wait(self):
        return self._civet_wait

    @property
    def edge_context(self):
        s = self._s
        if s.source == "final":
            return "final-"+self._final
        return "approach-"+s.edge_outcome if s.edge_outcome in {"ruin","full"} else "edge"

    def civet_edge(self, identifier, window, *, at):
        return self._transition(at, "civet:" + identifier, "civet_confirm", sensor_window=window)

    def civet_fallback(self, *, at):
        return self._transition(at, f"civet-fallback:{self.edge_window}", "civet_fallback")

    def _transition(self, at, command=None, action=None, repeat=False, input_clock=None, received_ns=None,
                    sensor_window=None):
        with self._lock:
            at = self._s.wall if at is None else at
            if not math.isfinite(at) or at < 0:
                raise ValueError("Некорректная отметка времени")
            if command is not None and self._store.has_command(self.id, command):
                command = action = None
            # Late deliveries serialize at the current instant. The command receipt
            # and all timer transitions in this call commit in a single transaction.
            before, rng_before = deepcopy(self._s), self._rng.getstate()
            notice = None
            try:
                self._advance_to(max(at, self._s.wall))
                phase_at_command = "paused" if self._s.paused else self._s.phase
                before_action = len(self._events)
                if action == "civet_confirm":
                    if (sensor_window == self.edge_window and not self._s.civet_fallback
                            and self._edge_confirm_allowed() and self._s.last_auto != self._s.time):
                        self._hold_edge("civet")
                elif action == "civet_fallback":
                    if self._edge_confirm_allowed():
                        self._s.civet_fallback = True
                        self._log("civet_manual_wait", event="edge")
                elif action and not repeat:
                    self._command(action)
                if self._events or command is not None:
                    if not self._store.record_game(self.id, self.public_state(), self._events, command=command):
                        self._s = before
                        self._rng.setstate(rng_before)
                    elif self.on_transition is not None:
                        notice = dict(action=action, command=command, input_clock=input_clock,
                                      phase=phase_at_command, events=self._events.copy(),
                                      effects=self._events[before_action:], received_ns=received_ns)
            except BaseException:
                self._s = before
                self._rng.setstate(rng_before)
                raise
            finally:
                self._events.clear()
            if notice is not None:
                self.on_transition(**notice)
            return self.public_state()

    def _advance_to(self, wall):
        s = self._s
        target = wall - (s.wall - s.time)
        s.wall = wall
        if s.paused or s.phase in {"question", "finished"}:
            return
        while s.phase != "finished":
            due = max(s.time, self._due())
            penalty = s.penalty
            expiry = penalty.deadline if penalty and not penalty.finished else None
            speed_up = s.speed_up_at if s.phase == "play" else None
            cue = s.temporary_dialogue_at if s.phase == "play" else None
            if speed_up is not None and s.temporary_until is not None and speed_up >= s.temporary_until:
                speed_up = None
            if expiry is not None:
                due = min(due, expiry)
            if speed_up is not None:
                due = min(due, speed_up)
            if cue is not None:
                due = min(due, cue)
            if due > target:
                s.time = target
                return
            s.time = due
            if due == expiry:
                self._end_penalty()
            elif due == speed_up:
                s.acceleration_step += 1
                s.tempo = max(1, round(self._cap * s.acceleration_step / self.ACCELERATION_STEPS))
                s.speed_up_at = (s.time + s.acceleration_period
                                 if s.acceleration_step < self.ACCELERATION_STEPS else None)
                self._log("tempo", pattern=s.pattern, bpm=s.tempo)
            elif due == cue:
                s.temporary_dialogue_at = None
                groups = (("Teasing strokes continue",) if s.pattern == "teasing" else
                          ("Frustrating", "Do not cum", "Better not have cum"))
                self._say("during_pattern", *groups)
            else:
                self._tick()

    def _due(self):
        s = self._s
        if s.phase == "edge_ready" and s.source == "penalty":
            return min(s.boundary, self._bonus_edge_deadline())
        if s.phase != "play":
            return s.boundary
        if s.temporary_until is not None:
            return (min(s.temporary_until, s.temporary_step_at)
                    if s.temporary_step_at is not None else s.temporary_until)
        p = s.penalty
        if p and not p.finished and p.deadline is not None:
            return min(s.next_task, p.deadline)
        if not any(self._remaining(k) for k in EVENTS):
            return min(s.next_task, self._final_due())
        return s.next_task

    def _final_due(self):
        available = self._s.available
        return max(self._nominal, available["edge"], available.get(self._final, 0))

    def _finish(self, reason):
        s = self._s
        s.phase, s.reason, s.event = "finished", reason, None
        s.paused = False
        self._say("finish", "Orgasm denied" if reason == "completed" and self._final == "denial" else "Game over")
        self._log("finished", reason=reason)

    def _credit(self, event, source):
        self._s.counts[event] += 1
        if event == 'ruin' or (event == 'full' and self._s.phase == 'full_active'):
            self._s.outcome_cue = (event, self._s.counts[event])
        self._log("credited", event=event, source=source, count=self._s.counts[event])
        if source in {"automatic", "penalty"}:
            self._s.last_auto = self._s.time

    def _rest(self, event, *, manual=True):
        s = self._s
        config = getattr(self._preset, event)
        rest = self._rng.randint(*config.rest)
        gap = self._interval(config.gap)
        s.available[event] = s.time + gap
        s.event, s.rest_event = None, event
        s.temporary_until = None
        s.temporary_dialogue_at = None
        self._begin_phase("rest", rest)
        if manual and s.penalty and not s.penalty.finished:
            self._next_task()
        if s.speed_up_at is not None:
            s.speed_up_at += rest
        self._log("rest", event=event, seconds=rest, gap=gap)
        if rest and manual and event in {"edge", "full"}:
            self._say("manual_event", "Premature edge" if event == "edge" else "Premature orgasm")
        elif rest and event in {"edge", "ruin"}:
            self._say("rest", "Edging cooldown" if event == "edge" else "After ruined orgasm")

    def _command(self, action):
        s = self._s
        if s.phase == "finished":
            return
        if action == "shown":
            self._log("media_shown", source="local")
            return
        if action == "stop_session":
            self._finish("player_stopped")
            return
        if action == "revoke_access":
            self._finish("access_revoked")
            return
        if action in {"wait_for_e", "enable_edge_timer"}:
            if self.civet_wait:
                return
            enabled = action == "enable_edge_timer"
            if enabled != s.edge_auto_confirm:
                s.edge_auto_confirm = enabled
                if s.phase == "edge_ready":
                    if enabled:
                        self._arm_edge_timer()
                    else:
                        s.boundary = math.inf
                self._log("edge_timer_enabled" if enabled else "edge_timer_disabled", event="edge", source="manual")
            return
        if s.phase == "question":
            if action == "continue":
                self._log("continued", source="manual")
                self._rest("full")
            elif action == "end":
                self._finish("player_stopped")
            return
        if action == "resume" and s.paused:
            s.paused = False
            self._log("resumed", source="manual")
        elif not s.paused and (action == "system_pause" or action == "pause" and action in self._actions()):
            s.paused = True
            self._log("paused", source="manual")
        elif action == "confirm_edge":
            if self._edge_confirm_allowed() and s.last_auto != s.time:
                self._hold_edge("manual")
        elif action == "confirm_full" and self._full_confirm_allowed():
            s.confirmed_full_bpm = self._bpm()
            self._credit("full", s.source)
            s.last_auto = s.time
            s.finale_step = -1
            self._advance_full_cooldown()
        elif not s.paused and s.phase == "ruin_active" and action == "confirm_ruin_active":
            self._confirm_ruin()
        elif not s.paused and s.phase == "lube" and action == "confirm_lube":
            s.lube_due = s.time + self._preset.stroking.lube.gap
            s.event = None
            self._log("lube_confirmed", event="lube")
            self._start_standard("key")
        elif action in self.KEYS and action in self._actions():
            event = self.KEYS[action]
            if s.last_auto == s.time:
                return
            if s.phase in self.EDGE_PHASES and event == "edge":
                if s.phase != "edge_hold":
                    self._hold_edge("manual")
                return
            if s.phase in self.EDGE_PHASES:
                self._leave_edge()
                s.edge_outcome = None
            delayed_ruin = s.phase in self.EDGE_PHASES or s.time < self.MANUAL_RUIN_INTRO_SECONDS
            ruin_edge_credited = s.phase == "ruin_active"
            if ruin_edge_credited:
                self._shift_pattern_after_ruin()
                if event == "ruin":
                    s.event = "ruin"
            if s.phase in {"rest", "ruin_recovery"} and s.speed_up_at is not None:
                # A replacement command discards the unplayed part of this phase.
                s.speed_up_at -= s.boundary - s.time
            self._manual(event, delayed_ruin=delayed_ruin and not ruin_edge_credited,
                         ruin_edge_credited=ruin_edge_credited)

    def _manual(self, event, *, delayed_ruin, ruin_edge_credited):
        s = self._s
        if s.event:
            self._log("confirmed" if s.event == event else "interrupted",
                      event=s.event, source="manual", assigned_by=s.source)
        if event == "ruin":
            s.event, s.source, s.ruin_started = "ruin", "manual", s.time
            self._log("ruin_marked", event="ruin", source="manual")
            if delayed_ruin:
                self._begin_phase("ruin_manual", self.MANUAL_RUIN_INTRO_SECONDS)
                self._say("manual_event", "Premature ruin")
            else:
                self._credit_manual_ruin(edge_already_credited=ruin_edge_credited)
            return
        excess_o = event == "full" and not self._remaining("full")
        if excess_o and self._final == "full":
            s.phase, s.event = "question", None
            self._log("early_o", event="full", source="manual", credited=False)
            return
        self._credit(event, "manual")
        if excess_o:
            config = self._preset.penalty
            if config.mode == "stop":
                self._finish("penalty")
                return
            if s.penalty is None:
                allowed = sorted(k for k in config.bonus if getattr(self._preset,k).enabled
                                 and not (k == "full" and self._final == "denial"))
                bonus = None
                if allowed and self._rng.randrange(100) < config.probability:
                    bonus = self._rng.choice(allowed)
                s.penalty = PenaltyRun(self._rng.randint(*config.patterns), bonus)
                self._log("penalty_triggered", source="manual")
        self._rest(event)

    def _edge_length(self):
        return self._rng.randint(*self._preset.edge.countdown), self._rng.randint(*self._preset.edge.phase)

    def _begin(self, event, source, length):
        s = self._s
        s.edge_window += 1
        s.civet_fallback = False
        countdown, duration = length
        s.event, s.source, s.event_duration = "edge", source, duration
        if source == "penalty":
            self._next_task()
        s.edge_outcome = self._final if source == "final" else (event if event != "edge" else None)
        s.edge_started = s.time
        self._begin_phase("countdown", countdown)
        self._log("countdown", event="edge", source=source, seconds=countdown)
        if s.edge_outcome in {"full", "ruin"} or self._dialogue_chance("anticipation", .30):
            self._say("outcome_anticipation", "Outcome anticipation", "Hard yet")
        else:
            self._say("edge_approach", "Edge")

    def _arm_edge_timer(self):
        s = self._s
        s.phase_started, s.boundary = s.time, s.time + 10
        if s.source == "penalty":
            s.boundary = min(s.boundary, self._bonus_edge_deadline())

    def _bonus_edge_deadline(self):
        s = self._s
        return s.penalty.deadline - s.event_duration

    def _hold_edge(self, source):
        s = self._s
        s.edge_confirmation = source
        s.hold_started = s.time
        self._begin_phase("edge_hold", s.event_duration)
        self._log("event_started", event="edge", source=source, seconds=s.event_duration)
        self._say("edge_hold", "Edging")

    def _leave_edge(self):
        s = self._s
        if s.speed_up_at is not None:
            s.speed_up_at += s.time - s.edge_started

    def _begin_ruin(self, source):
        s = self._s
        s.event, s.source, s.ruin_started = "ruin", source, s.time
        self._begin_phase("ruin_active", math.inf)
        self._log("event_started", event="ruin", source=source)
        self._say("ruin", "Ruined orgasm")

    def _confirm_ruin(self):
        s = self._s
        self._log("ruin_confirmed", event="ruin", source=s.source, confirmation="manual")
        self._shift_pattern_after_ruin()
        self._credit("ruin", s.source)
        s.last_auto = s.time
        if s.source == "final":
            self._begin_phase("ruin_final_rest", self.RUIN_FINAL_REST_SECONDS)
        else:
            self._rest("ruin", manual=False)

    def _shift_pattern_after_ruin(self):
        s = self._s
        if s.speed_up_at is not None:
            s.speed_up_at += s.time - s.ruin_started

    def _credit_manual_ruin(self, *, edge_already_credited=False):
        s = self._s
        self._shift_pattern_after_ruin()
        if not edge_already_credited:
            s.incidental_edges += 1
            self._credit("edge", "manual")
        self._credit("ruin", "manual")
        s.controls_locked_until = s.time + self.MANUAL_RUIN_LOCK_SECONDS
        self._rest("ruin")

    def _begin_full(self):
        self._s.event = "full"
        self._begin_phase("full_active", math.inf)
        self._log("event_started", event="full", source=self._s.source)
        self._say("full", "Cum")

    def _advance_full_cooldown(self):
        s = self._s
        s.finale_step += 1
        if s.finale_step == len(self.FULL_COOLDOWN):
            if s.source == "final":
                self._finish("completed")
            else:
                self._rest("full", manual=False)
            return
        self._begin_phase("full_cooldown", self.FULL_COOLDOWN[s.finale_step][0])
        self._log("tempo", event="full", source=s.source, bpm=self._bpm())

    def _tick(self):
        s = self._s
        if s.phase == "warmup":
            self._start_standard()
        elif s.phase == "countdown":
            self._begin_phase("edge_ready", math.inf)
            if s.edge_auto_confirm and not self.civet_wait:
                self._arm_edge_timer()
            self._log("edge_ready", event="edge", source=s.source)
        elif s.phase == "edge_ready":
            if s.time >= s.boundary:
                self._hold_edge(s.source)
            else:
                self._cancel_bonus_edge()
        elif s.phase == "edge_hold":
            self._leave_edge()
            s.last_auto = s.time
            outcome, s.edge_outcome = s.edge_outcome, None
            if s.source == "final":
                self._credit("edge", "final")
                self._start_final()
            elif outcome:
                s.incidental_edges += 1
                self._credit("edge", s.source)
                s.available["edge"] = s.time + self._interval(self._preset.edge.gap)
                if outcome == "ruin":
                    self._begin_ruin(s.source)
                else:
                    self._begin_full()
            else:
                self._credit("edge", s.edge_confirmation)
                self._rest("edge", manual=False)
        elif s.phase == "full_cooldown":
            self._advance_full_cooldown()
        elif s.phase == "ruin_manual":
            self._credit_manual_ruin()
        elif s.phase == "ruin_final_rest":
            self._finish("completed")
        elif s.phase == "ruin_recovery":
            self._start_standard(bpm=s.tempo)
        elif s.phase == "final":
            if s.event != "denial":
                self._credit(s.event, "final")
            self._finish("completed")
        elif s.phase == "rest":
            self._log("rest_ended")
            event, s.rest_event = s.rest_event, None
            p = s.penalty
            if p and not p.finished:
                s.phase = "play"
                if p.deadline is None:
                    p.deadline = s.time + self._preset.penalty.seconds
                    self._log("penalty_started")
                    if p.patterns or p.bonus:
                        self._say("penalty", "Post orgasm torture")
                    if not p.patterns and not p.bonus:
                        self._end_penalty()
            elif event == "ruin":
                s.base_bpm = s.tempo = self._standard_bpm("key")
                s.pattern = "steady"
                s.speed_up_at = None
                self._begin_phase("ruin_recovery", self.RUIN_RECOVERY_SECONDS)
            else:
                self._start_standard("key")
        elif s.temporary_until is not None:
            self._temporary_turn()
        elif s.penalty and not s.penalty.finished:
            self._penalty_turn(s.penalty)
        else:
            self._normal_turn()

    def _temporary_turn(self):
        s = self._s
        if s.time >= s.temporary_until or not (s.light_durations or s.random_tempos):
            self._start_standard("temporary")
        elif s.light_durations:
            s.pattern = "red_light" if s.pattern == "green_light" else "green_light"
            s.temporary_step_at = s.time + s.light_durations.pop(0)
            if s.pattern == "red_light":
                self._say("light", "Stroke red-light", "Stroke tempo stop")
            else:
                self._say("light", "Stroke green-light")
            self._log("pattern", pattern=s.pattern, bpm=self._bpm())
        else:
            low, high = s.random_tempos
            s.tempo = low if s.tempo == high else high
            s.temporary_step_at = s.time + 2
            self._log("tempo", pattern=s.pattern, bpm=s.tempo)

    def _normal_turn(self):
        s = self._s
        pending = {k: self._remaining(k) for k in EVENTS if self._remaining(k)}
        ready = [k for k in pending if self._available_at(k) <= s.time]
        if not pending and self._final_due() <= s.time:
            self._begin("edge", "final", self._edge_length())
            return
        edge_seconds = self._preset.edge.countdown[0] + self._preset.edge.phase[0]
        minimum_lengths = {
            "edge": edge_seconds,
            "ruin": edge_seconds + self.RUIN_RECOVERY_SECONDS,
            "full": edge_seconds + sum(seconds for seconds, _ in self.FULL_COOLDOWN),
        }
        work_left = sum(count * (self._preset.interval[0] + minimum_lengths[k] + getattr(self._preset, k).rest[0])
                        for k, count in pending.items())
        lube = self._preset.stroking.lube
        weights = [pending[key] * 100 for key in ready]
        if lube.enabled and lube.weight and s.time >= s.lube_due:
            ready.append("lube")
            weights.append(lube.weight)
        if ready and self._rng.random() < key_probability(s.time, self._nominal, self._opening, work_left):
            event = self._rng.choices(ready, weights=weights, k=1)[0]
            if event == "lube":
                s.event, s.source = "lube", "automatic"
                self._begin_phase("lube", math.inf)
                self._log("event_started", event="lube", source=s.source)
            else:
                self._begin(event, "automatic", self._edge_length())
        elif self._temporary_patterns:
            self._start_temporary()
        else:
            self._start_standard()

    def _start_final(self):
        self._s.event = self._final
        self._log("final_started", event=self._s.event, source="final")
        if self._final == "full":
            self._begin_full()
        elif self._final == "ruin":
            self._begin_ruin("final")
        else:
            self._begin_phase("final", 0)

    def _available_at(self, event):
        s = self._s
        return max(s.available["edge"], s.available[event])

    def _penalty_turn(self, p):
        s = self._s
        if s.time < p.deadline:
            if p.bonus and self._available_at(p.bonus) <= s.time:
                length = self._edge_length()
                wait = 10 if s.edge_auto_confirm else 0
                if s.time + sum(length) + wait <= p.deadline:
                    bonus, p.bonus = p.bonus, None
                    self._begin(bonus, "penalty", length)
                    return
                p.bonus = None
            if p.patterns:
                p.patterns -= 1
                if self._temporary_patterns:
                    self._start_temporary("penalty")
                else:
                    self._log("pattern_continued", source="penalty", pattern="steady", bpm=s.tempo)
                    self._next_task()
                return
            if p.bonus:
                s.next_task = max(s.next_task, self._available_at(p.bonus))
                return
        self._end_penalty()

    def _cancel_bonus_edge(self):
        s = self._s
        self._log("interrupted", event="edge", source="penalty")
        self._leave_edge()
        s.edge_outcome = None
        s.phase, s.event = "play", None
        if not s.penalty.finished:
            self._next_task()

    def _end_penalty(self):
        s = self._s
        s.penalty.finished = True
        if s.source == "penalty" and s.phase in {"countdown", "edge_ready"}:
            if s.phase == "edge_ready" and s.boundary == s.time and not s.event_duration:
                self._hold_edge("penalty")
            else:
                self._cancel_bonus_edge()
        self._log("penalty_ended")
        if s.phase == "play":
            self._start_standard("key")
