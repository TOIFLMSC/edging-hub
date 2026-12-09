"""One monotonic beat timeline for the DAC buffer and the browser's playhead."""
from dataclasses import dataclass, replace
from functools import lru_cache
from math import ceil, exp, floor, pi, sin, sqrt
from threading import Lock

MASKS = {"three": (1,1,1,0,0,0), "four": (1,1,1,1,0,0,0,0), "three_two": (1,1,1,0,0),
         "descending": (1,1,1,1,0,1,1,1,0,1,1,0)}
SILENT = {"rest", "finished", "final"}
CLICK_SECONDS = .012
MAX_BEAT_WAIT = .5
TRACK_WINDOW_SECONDS = 8
GAME_PREVIEW_LEAD = .12


@dataclass(frozen=True)
class TempoRamp:
    start: float
    seconds: float
    initial: float
    target: float

    def bpm_at(self, when):
        fraction = max(0., min(1., (when - self.start) / self.seconds))
        return self.initial + (self.target - self.initial) * fraction

    def beats_at(self, when):
        elapsed = when - self.start
        inside = max(0., min(self.seconds, elapsed))
        beats = inside * (self.initial + self.bpm_at(self.start + inside)) / 2
        beats += min(0., elapsed) * self.initial + max(0., elapsed - inside) * self.target
        return beats / 60

    def time_at(self, beats):
        total = self.seconds * (self.initial + self.target) / 120
        if beats <= 0:
            return self.start + beats * 60 / self.initial
        if beats >= total:
            return self.start + self.seconds + (beats - total) * 60 / self.target
        # Invert the integrated linear BPM without subtracting nearly equal roots.
        final_bpm = sqrt(self.initial ** 2 + 120 * beats * (self.target - self.initial) / self.seconds)
        return self.start + 120 * beats / (self.initial + final_bpm)


@dataclass(frozen=True)
class Segment:
    start: float
    pattern: str
    bpm: int
    first_beat: int = 0
    phase_offset: float = 0.
    ramp: TempoRamp | None = None
    mask_offset: int = 0

    @property
    def period(self):
        return 60 / self.bpm

    @property
    def mask(self):
        if self.pattern.startswith(("cluster:", "custom:")):
            mask = encoded_mask(self.pattern)
        else:
            mask = MASKS.get(self.pattern, (1,))
        offset = self.mask_offset % len(mask)
        return mask[offset:] + mask[:offset] if offset else mask

    def position(self, at):
        elapsed_beats = (self.ramp.beats_at(at) - self.ramp.beats_at(self.start)
                         if self.ramp else (at - self.start) / self.period)
        return self.first_beat + self.phase_offset + elapsed_beats

    def beat_at(self, index):
        position = index - self.phase_offset
        if self.ramp:
            return self.ramp.time_at(self.ramp.beats_at(self.start) + position)
        return self.start + position * self.period

    def bpm_at(self, at):
        return round(self.ramp.bpm_at(at)) if self.ramp else self.bpm

    def matches(self, pattern, bpm, ramp, now):
        if self.pattern != pattern:
            return False
        if ramp is not None:
            return self.ramp is not None and replace(self.ramp, start=ramp.start) == ramp
        if self.ramp:
            return now >= self.ramp.start + self.ramp.seconds and self.ramp.target == bpm
        return self.bpm == bpm


@dataclass(frozen=True)
class Timeline:
    current: Segment | None = None
    pending: Segment | None = None
    frozen: float | None = None
    hidden: bool = False
    history: tuple[tuple[Segment, float], ...] = ()
    resume_at: float = 0.

    def segment(self, at):
        return self.pending if self.pending and at >= self.pending.start else self.current


@lru_cache(maxsize=4)
def click(rate):
    return tuple(.37 * exp(-i / (.003 * rate)) * sin(2*pi*1300*i/rate)
                 for i in range(round(CLICK_SECONDS * rate)))


@lru_cache(maxsize=128)
def encoded_mask(pattern):
    return tuple(int(beat) for beat in pattern.split(":", 1)[1])


class Metronome:
    def __init__(self, *, preview_lead=0.):
        self.timeline = Timeline()
        self.volume = .65
        self._preview_lead = preview_lead
        self._schedule_lock = Lock()
        self._rendered_until = 0.
        self._stop_at = None

    def reset(self):
        with self._schedule_lock:
            self.timeline = Timeline()
            self._rendered_until = 0.
            self._stop_at = None

    @property
    def first(self):
        return self.timeline.current.start

    @staticmethod
    def game_stop_at(game, state, now):
        timed = (state["phase"] in {"edge_ready", "edge_hold", "full_cooldown"}
                 or state["pattern"] == "green_light") and state["bpm"]
        remaining = game.audio_time_remaining() if timed else None
        return now + remaining if remaining is not None else None

    def sync_game(self, game, state, now, *, scheduled_start=False, replace_start=False):
        stop_at = self.game_stop_at(game, state, now)
        curve = game.audio_ramp()
        ramp = None
        if curve:
            start, seconds, initial, target = curve
            if seconds > 0 and initial != target:
                ramp = TempoRamp(now - state["elapsed"] + start, seconds, initial, target)
        self.update(state["pattern"], state["bpm"], state["phase"], now, stop_at=stop_at, ramp=ramp,
                    scheduled_start=scheduled_start, replace_start=replace_start)
        if state["phase"] == "play" and state["pattern"].startswith("cluster:"):
            line = self.timeline
            segment = line.pending or line.current
            if segment and segment.pattern == state["pattern"]:
                game.align_cluster(state["elapsed"] + segment.beat_at(0) - now)

    def update(self, pattern, bpm, phase, now, *, stop_at=None, ramp=None, scheduled_start=False, replace_start=False):
        with self._schedule_lock:
            previous_stop = self._stop_at
            self._stop_at = stop_at
            self._update(pattern, bpm, phase, now, previous_stop, ramp, scheduled_start, replace_start)

    def _update(self, pattern, bpm, phase, now, previous_stop, ramp, scheduled_start, replace_start):
        line = self.timeline
        if phase in {"paused", "question","rest"}:
            if line.frozen is None:
                frozen = max(now, line.resume_at, self._rendered_until)
                if previous_stop is not None:
                    frozen = min(frozen, previous_stop)
                line = replace(line, frozen=frozen, resume_at=0.)
            self.timeline = replace(line, hidden=line.hidden or phase=="rest")
            return
        if phase in SILENT or not bpm:
            self.timeline = Timeline()
            return
        if scheduled_start:
            source, ordinal = None, 0
            if line.frozen is not None:
                source = line.segment(line.frozen)
                if source is not None:
                    ordinal = ceil(source.position(line.frozen))
            elif replace_start and line.current is not None:
                source = line.current
                ordinal = source.first_beat
            mask_offset = (ordinal - source.first_beat + source.mask_offset
                           if source is not None and source.pattern == pattern else 0)
            self.timeline = Timeline(Segment(now, pattern, bpm, ordinal, ramp=ramp, mask_offset=mask_offset),
                                     resume_at=now)
            return
        if line.frozen is not None:
            resume_at = max(now, self._rendered_until)
            delta = resume_at - line.frozen
            def shifted(segment):
                if segment is None:
                    return None
                curve = replace(segment.ramp, start=segment.ramp.start + delta) if segment.ramp else None
                return replace(segment, start=segment.start + delta, ramp=curve)
            history = tuple((shifted(segment), end + delta) for segment, end in line.history)
            line = Timeline(shifted(line.current), shifted(line.pending), history=history, resume_at=resume_at)
        if line.pending and now >= line.pending.start:
            boundary = line.pending.start
            history = tuple((segment, end) for segment, end in line.history
                            if end >= boundary - TRACK_WINDOW_SECONDS)
            if line.current and line.current.first_beat < line.pending.first_beat:
                history = (*history, (line.current, boundary))
            line = Timeline(line.pending, history=history, resume_at=line.resume_at)
        elif line.pending and line.pending.start < self._rendered_until:
            # The audio callback already committed the switch. Reconsider new
            # input once the playhead actually enters that segment.
            self.timeline = line
            return
        current = line.current
        if current is None:
            self.timeline = Timeline(Segment(max(now+.08,self._rendered_until),pattern,bpm,ramp=ramp))
        elif current.matches(pattern, bpm, ramp, now):
            self.timeline = Timeline(current, history=line.history, resume_at=line.resume_at)
        elif line.pending and line.pending.matches(pattern, bpm, ramp, now):
            self.timeline = line
        else:
            horizon = max(now, self._rendered_until)
            regular_change = (phase in {"play", "event"}
                              and current.pattern != "warmup"
                              and pattern != "acceleration"
                              and (current.pattern != pattern or pattern == "steady"))
            if regular_change:
                horizon = max(horizon, now + self._preview_lead)
            index = max(0, ceil(current.position(horizon) - current.first_beat))
            following_beat = current.beat_at(index)
            stepped_tempo = pattern == "acceleration" or current.pattern == pattern == "random"
            fractional = current.pattern == "warmup" or stepped_tempo or phase in {
                "countdown", "edge_ready", "edge_hold", "full_active", "full_cooldown",
                "outcome_ready", "ruin_cue", "ruin_active", "ruin_recovery",
            }
            if fractional or (regular_change and following_beat > horizon + MAX_BEAT_WAIT):
                # Apply timed tempo changes before the next old beat even at low BPM.
                # Keep the fractional beat position at the first writable sample time.
                position = current.position(horizon)
                index = floor(position) - current.first_beat
                if index >= 0 and current.mask[index % len(current.mask)]:
                    # Let an audible click finish before the next segment takes over.
                    horizon = max(horizon, current.beat_at(index) + CLICK_SECONDS)
                    position = current.position(horizon)
                first_beat = ceil(position)
                next_beat = Segment(horizon, pattern, bpm, first_beat, position - first_beat, ramp)
            else:
                next_beat = Segment(following_beat, pattern, bpm, current.first_beat + index, ramp=ramp)
            self.timeline = Timeline(current, next_beat, history=line.history, resume_at=line.resume_at)

    def frame(self, now, *, hide_cutoff=False):
        with self._schedule_lock:
            line = self.timeline
            stop_at = None if hide_cutoff else self._stop_at
        at = max(now, line.resume_at) if line.frozen is None else line.frozen
        segment = line.segment(at)
        if segment is None or line.hidden or (stop_at is not None and now >= stop_at):
            return dict(position=0,bpm=0,mask=[],moving=False)
        position = segment.position(at)
        segments = [s for s, _ in line.history] + [line.current]
        if line.pending:
            segments.append(line.pending)
        first = max(0, floor(position) - 13)
        # Include the last mask before the visible window, and any switches after it.
        while len(segments) > 1 and segments[1].first_beat <= first:
            segments.pop(0)
        frame = dict(position=position, bpm=segment.bpm_at(at), mask=list(segment.mask),
                     moving=line.frozen is None, pattern=segment.pattern,
                     runs=[(s.first_beat, s.mask) for s in segments],
                     clock=round(at, 6), sent_at=now, ticks=self._track_ticks(line, at))
        if line.resume_at > now:
            frame["delay"] = line.resume_at - now
        if stop_at is not None:
            frame["stop_in"] = stop_at - now
        if line.pending and at < line.pending.start:
            frame["next"] = dict(in_seconds=line.pending.start - at,
                                 beat=line.pending.position(line.pending.start), bpm=line.pending.bpm_at(line.pending.start),
                                 pattern=line.pending.pattern)
        return frame

    def motion_frame(self, now, *, preparing=False, lookahead=0., include_before_resume=False):
        with self._schedule_lock:
            line, stop_at = self.timeline, self._stop_at
        if (line.current is None or line.frozen is not None or line.hidden
                or (stop_at is not None and now >= stop_at)):
            return {"moving": False}
        if now < line.resume_at and not preparing:
            return {"moving": True, "clock": now, "ticks": []}
        segments = [line.current, *(segment for segment, _ in line.history)]
        if line.pending:
            segments.append(line.pending)
        slowest = min(min(s.ramp.initial, s.ramp.target) if s.ramp else s.bpm for s in segments)
        # Movement needs the end marker even when only the start of a slow beat is in the buffer.
        window = max(TRACK_WINDOW_SECONDS, 60 / slowest + max(lookahead, MAX_BEAT_WAIT))
        ticks = self._track_ticks(line, now, window=window)
        if line.resume_at and not include_before_resume:
            ticks = [tick for tick in ticks if tick[1] >= round(line.resume_at, 6)]
        return {"moving": True, "clock": now, "stop_at": stop_at, "ticks": ticks}

    @staticmethod
    def _track_ticks(line, at, *, window=TRACK_WINDOW_SECONDS):
        start, end = at - window, at + window
        segments = (*line.history, (line.current, line.pending.start if line.pending else end))
        if line.pending:
            segments = (*segments, (line.pending, end))
        ticks = []
        for segment, boundary in segments:
            stop = min(boundary, end)
            if stop <= start:
                continue
            index = max(0, floor(segment.position(start) - segment.first_beat))
            while (when := segment.beat_at(index)) < stop:
                if when >= start:
                    ticks.append((segment.first_beat + index, round(when, 6), segment.mask[index % len(segment.mask)]))
                index += 1
        return ticks

    def render(self, output, start, rate):
        samples = memoryview(output).cast("B").cast("f")
        end = start + len(samples)/rate
        with self._schedule_lock:
            self._rendered_until = max(self._rendered_until, end)
            line, gain, stop_at = self.timeline, self.volume, self._stop_at
        samples.cast("B")[:] = bytes(len(samples)*4)
        if stop_at is not None:
            end = min(end, stop_at)
        if line.frozen is not None or end <= max(start, line.resume_at) or gain == 0:
            return
        pulse = click(rate)
        first_sample = max(0, round((line.resume_at - start) * rate))
        for segment in (line.current,line.pending):
            if not segment or segment.start >= end:
                continue
            stop = min(end,line.pending.start) if segment is line.current and line.pending else end
            first = max(0, floor(segment.position(start) - segment.first_beat))
            index = first
            while (t := segment.beat_at(index)) < stop:
                if segment.mask[index % len(segment.mask)] and t >= line.resume_at - .5 / rate:
                    offset = round((t-start)*rate)
                    length = min(len(pulse), len(samples)-offset, round((stop-t)*rate))
                    for i in range(max(0, first_sample - offset),length):
                        samples[offset+i] = pulse[i]*gain
                index += 1
