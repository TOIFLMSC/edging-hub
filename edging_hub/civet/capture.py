from collections import deque
from dataclasses import dataclass
from time import perf_counter_ns
from uuid import uuid4

from .calibration import Calibration, PHASES
from .detectors import DetectorPair, Parameters
from .recordings import CivetRecordings
from .refill import Refill
from .stream import CivetStream, Sample
from .wave_zone import ZoneDetector

MANUAL_ACTIONS = {"E", "R", "O", "confirm_edge", "confirm_full", "confirm_ruin_active"}
JOURNAL_FIELDS = {"kind", "time", "bpm", "event", "source", "reason", "seconds", "confirmation",
                  "count", "credited", "pattern"}
PRIVATE_EVENTS = {"dialogue", "media_shown"}
EPISODE_PHASES = {"countdown", "edge_ready", "edge_hold", "ruin_active", "ruin_manual", "full_active"}
CONNECTED = {"waiting", "streaming", "stale"}


@dataclass(frozen=True)
class Run:
    game_id: str
    mode: str
    started_ns: int
    parameters: dict
    blind: bool
    use: str
    with_handy: bool


class CivetCapture:
    def __init__(self, path, transport):
        self.log = CivetRecordings(path)
        self.calibration = Calibration(self.log)
        self.samples = deque(maxlen=120)
        self.reference_samples = deque(maxlen=400)
        self.stream = CivetStream(transport, on_event=self.on_sensor_event)
        self.snapshot = None
        self.episode_id = None
        self.episode_anchored = False
        self.run = None
        self.observer = None
        self.observed_gaps = 0
        self.record_from_ns = 0
        self.enabled = False
        self.pending = deque(maxlen=self.log.capacity)
        self.pending_truncated = False
        self.disabled_before_attach = False
        self.visible = False
        self.scale = None
        self.display_origin = None
        self.profiles = {}
        self.detectors = {}
        self.candidates = deque(maxlen=32)
        self.live_phase = None
        self.live_window = None
        self.last_automatic = None
        self.false_marks = set()
        self.zeroing = False
        self.stream_epoch = str(uuid4())
        self.refill = Refill()

    def on_sensor_event(self, event):
        # The callback may predate the current recording even on a fast link.
        echo = event.pop("echo_ns", None)
        if echo is not None and self.run and self.enabled and echo < self.record_from_ns:
            return
        if event["kind"] == "browser_backlog":
            # Never replay delayed telemetry into calibration, control or refill.
            if self.run and self.run.mode == "service" and self.enabled and not self.refill.state and echo:
                self.append(event)
            return
        if event["kind"] == "pressure":
            if self.run is not None:
                if self.refill.update(event, self.live_phase):
                    self.samples.clear()
                    self.reference_samples.clear()
                    self.candidates.clear()
                    self.append({"kind":"gap","received_ns":event["received_ns"],"reason":"civet_refill"})
                if self.refill.state is not None:
                    return
            timing = event.get("browser")
            event = {k: v for k, v in event.items() if k != "browser"}
            event["baseline_matches"] = self.stream.baseline_matches
            self.samples.append(event)
            self.reference_samples.append(event)
            if self.run is not None:
                self.visible = True
            self.attach(event["received_ns"])
        elif event["kind"] == "reporting_enabled":
            if self.run is not None:
                self.visible = True
                self.refresh_scale()
            self.attach(event["received_ns"])
            event = event | {"device":self.device}
        elif event["kind"] == "gap":
            self.refill.discontinuity()
            self.samples.clear()
            self.reference_samples.clear()
            self.display_origin = None
            self.candidates.clear()
            for detector in self.detectors.values():
                detector.reset()
        if event["kind"] != "pressure":
            self.append(event)
            return
        if self.run is not None and self.run.mode == "service" and self.enabled:
            # Keep diagnostics in the private recording only, never in UI samples.
            record = event.copy()
            if timing is not None:
                record["browser"] = timing
            if self.append(record):
                self.observe(record)
        else:
            self.append(event)
        self.evaluate(event)

    def observe(self, event):
        # Keep observing after the manual mark and outside eligible windows.
        # Shadow events must never reach the candidate queue or calibration.
        if self.observer is None or not self.enabled or self.live_phase == "paused":
            return
        # The journal also creates gaps internally on overflow or storage errors.
        if self.log.gaps != self.observed_gaps:
            self.observer.reset()
            self.observed_gaps = self.log.gaps
        sample = Sample(event["received_ns"], event["local_seq"], event["generation"],
                        event["pressure_kpa"], event["quality"])
        try:
            zone = self.observer.update(sample)
            # No await between enqueue and enrichment. Each sample owns a fresh trace.
            event["wave_trace"] = self.observer.trace
        except Exception:
            # Losing the experiment must not interrupt raw capture or the game.
            self.observer = None
            self.append(dict(kind="wave_error", algorithm="wave_v2", received_ns=sample.received_ns))
            return
        if zone and zone.detected:
            self.append(dict(kind="wave_observation", algorithm="wave_v2", received_ns=zone.at_ns,
                             generation=sample.generation, local_seq=sample.local_seq, phase=self.live_phase,
                             window=self.live_window, wave=zone.wave, smooth=zone.smooth,
                             prominence=zone.prominence, lead=zone.lead, approach=zone.approach,
                             roughness=zone.roughness, background_roughness=zone.background_roughness))
        if zone and self.observer.trace["v21"]:
            self.append(dict(kind="wave_v21_observation", algorithm="wave_v2_1", received_ns=zone.at_ns,
                             generation=sample.generation, local_seq=sample.local_seq, phase=self.live_phase,
                             window=self.live_window, v2=zone.detected, held_ms=self.observer.trace["held_ms"]))

    def status(self, enabled):
        stream = self.stream.status()
        if self.refill.state is not None:
            stream["sample"] = None
        return stream | {
            "recording": self.log.active.game_id if self.log.active and self.enabled else None,
            "recording_error": self.log.error,
            "recording_enabled": enabled,
            "samples": list(self.samples),
        }

    def begin(self, game_id, mode, at, *, parameters, enabled=True, blind=False, use="record", with_handy=False):
        self.snapshot = None
        self.episode_id = None
        self.episode_anchored = False
        self.pending.clear()
        self.pending_truncated = False
        self.disabled_before_attach = not enabled
        self.observer = ZoneDetector() if mode == "service" else None
        if self.observer is not None:
            use = "record"
        self.run = Run(game_id, mode, at, parameters, blind, use, with_handy)
        self.record_from_ns = at
        self.refill = Refill()
        self.profiles = self.calibration.active.copy()
        self.detectors = {}
        for purpose, profile in tuple(self.profiles.items()):
            try:
                self.detectors[purpose] = DetectorPair(Parameters.model_validate(profile["parameters"]))
            except (KeyError,ValueError):
                self.profiles.pop(purpose)
        self.refresh_scale()
        self.candidates.clear()
        self.last_automatic = None
        self.false_marks.clear()
        self.live_phase = self.live_window = None
        self.visible = self.stream.state in CONNECTED
        self.enabled = enabled
        if self.stream.state in CONNECTED:
            self.attach(at)

    @property
    def device(self):
        selected = self.stream.selected
        return (selected.fingerprint or selected.id) if selected else None

    def refresh_scale(self):
        profile = self.profiles.get("edge") or self.profiles.get("early")
        self.scale = None
        if profile is not None and profile["device"] == self.device and self.stream.state in CONNECTED:
            p = profile["parameters"]
            self.scale = {"baseline_kpa": p["baseline_kpa"], "span_kpa": max(.1, 2*p["threshold_kpa"])}
            self.stream.set_baseline(p["baseline_kpa"], tolerance_kpa=max(.35, 4*p["noise_kpa"]))
        else:
            self.stream.clear_baseline()

    def change_profile(self, profile):
        if self.run is None or self.run.blind:
            raise ValueError("В слепом прогоне ревизия фиксируется на старте")
        purpose = profile["purpose"]
        manual = profile | {"audit": None}
        self.profiles[purpose] = manual
        self.detectors[purpose] = DetectorPair(Parameters.model_validate(profile["parameters"]))
        self.candidates.clear()
        self.refresh_scale()
        self.append({"kind":"profile_revision","received_ns":perf_counter_ns(),
                     "purpose":purpose,"profile_revision":profile["id"]})

    def evaluate(self, event):
        if self.run is None or event["quality"] != "fresh":
            return
        sample = Sample(event["received_ns"], event["local_seq"], event["generation"],
                        event["pressure_kpa"], event["quality"])
        for purpose, detector in self.detectors.items():
            profile = self.profiles[purpose]
            if profile["device"] != self.device:
                continue
            decisions = detector.update(sample, phase=self.live_phase, window=self.live_window)
            if self.live_phase != PHASES[purpose]:
                continue
            for decision in decisions:
                if decision.algorithm != profile["algorithm"]:
                    continue
                candidate = {"kind":"candidate","id":str(uuid4()),"received_ns":decision.at_ns,
                             "phase":self.live_phase,"purpose":purpose,"score":decision.score,
                             "algorithm":decision.algorithm,"generation":decision.generation,
                             "window":self.live_window,"profile_revision":profile["id"]}
                self.append(candidate)
                if self.run.use != "record" and not self.run.blind and self.run.mode == "battle":
                    self.candidates.append(candidate)

    def edge_scopes(self):
        profile = self.profiles.get("edge",{})
        return self.calibration.audited_contexts.get(profile.get("audit"),frozenset())

    def allowed(self, purpose, *, handy, context=None):
        if self.run is None or self.run.use != "auto" or self.run.blind or self.run.mode != "battle":
            return False
        profile = self.profiles.get(purpose)
        return bool(self.stream.state in CONNECTED and profile
                    and profile.get("audit") in self.calibration.valid_audits and profile["device"] == self.device
                    and profile["source"] == self.stream.transport.source
                    and profile["setup"]["with_handy"] == self.run.with_handy == handy
                    and (purpose != "edge" or bool(self.edge_scopes()) and (context is None or context in self.edge_scopes()))
                    and (purpose == "edge" and not handy or (profile["id"],purpose) in self.calibration.motion_clearances))

    def result(self, candidate, outcome):
        self.append({"kind":"decision","received_ns":perf_counter_ns(),"candidate_id":candidate["id"],
                     "purpose":candidate["purpose"],"outcome":outcome,"profile_revision":candidate["profile_revision"]})
        if outcome == "accepted" and candidate["purpose"] == "edge":
            self.last_automatic = candidate["id"]

    def false_edge(self, identifier):
        if not self.enabled or self.last_automatic != identifier:
            raise ValueError("Нет такого автоподтверждения Civet в текущей записи")
        if identifier not in self.false_marks:
            self.false_marks.add(identifier)
            self.append({"kind":"false_edge","received_ns":perf_counter_ns(),"candidate_id":identifier})

    def finish_refill(self):
        baseline = self.refill.finish()
        for detector in self.detectors.values():
            detector.rebase(baseline)
        if self.scale is not None:
            profile = self.profiles.get("edge") or self.profiles.get("early")
            parameters = profile["parameters"]
            self.stream.baseline_matches = (self.stream.baseline_matches is True
                                            and abs(baseline-parameters["baseline_kpa"])
                                            <= max(.35, 4*parameters["noise_kpa"]))
            self.scale = self.scale | {"baseline_kpa":baseline}
        self.display_origin = baseline
        # A refill is not a new calibration or authorization for device automation.
        self.append({"kind":"refill_recovered","received_ns":perf_counter_ns(),"baseline_kpa":baseline})

    def motion(self):
        if self.run is None or self.run.blind or not self.visible or self.refill.state is not None:
            return None
        status = self.stream.status()
        sample = status["sample"]
        if status["state"] != "streaming" or sample is None or sample["quality"] != "fresh":
            return {"sample": None,"epoch":self.stream_epoch}
        if self.display_origin is None:
            self.display_origin = sample["pressure_kpa"]
        scale = self.scale or {"baseline_kpa":self.display_origin,"span_kpa":2,"provisional":True}
        return {"sample": sample, "age_ms": status["age_ms"], "scale": scale,"epoch":self.stream_epoch}

    def attach(self, at):
        run = self.run
        if not self.enabled or run is None or self.log.active is not None:
            return
        self.log.begin(run.game_id, run.mode, self.stream.transport.source, run.started_ns)
        self.log.append({
            "kind": "context", "received_ns": run.started_ns, "source": self.stream.transport.source,
            "generation": self.stream.generation, "state": self.stream.state,
            "profile_revision": self.profiles.get("edge", {}).get("id"), "parameters": run.parameters,
            "profiles": {key: profile["id"] for key,profile in self.profiles.items()},
            "blind": run.blind, "device": self.device, "with_handy":run.with_handy,
            **({"observer": "wave_v2", "observers": ["wave_v2", "wave_v2_1"]}
               if self.observer is not None else {}),
        })
        if at > run.started_ns:
            reason = "recording_disabled" if self.disabled_before_attach else "awaiting_sensor"
            if self.pending_truncated:
                reason = "preconnect_overflow"
            self.log.append(dict(kind="gap", received_ns=run.started_ns, end_ns=at, reason=reason))
            if self.pending_truncated or self.disabled_before_attach:
                self.log.active.incomplete = True
        while self.pending:
            self.log.append(self.pending.popleft())

    def append(self, row) -> bool:
        if self.observer is not None and row["kind"] == "refill_recovered":
            self.observer.reset()
        if not self.enabled or self.run is None:
            return False
        if self.log.active is not None:
            return self.log.append(row)
        else:
            if len(self.pending) == self.pending.maxlen:
                self.pending_truncated = True
                first = self.pending[0]
                if first.get("episode_start") and first.get("episode_id") == self.episode_id:
                    self.episode_anchored = False
            self.pending.append(row)
            return True

    def change_recording(self, enabled):
        if self.run is None or self.enabled == enabled:
            return
        self.enabled = enabled
        if self.observer is not None:
            self.observer.reset()
        self.snapshot = None
        now = perf_counter_ns()
        self.record_from_ns = now
        if self.log.active is not None:
            if enabled:
                self.log.append(dict(kind="recording_resumed", received_ns=now))
            else:
                self.log.active.incomplete = True
                self.log.append(dict(kind="gap", received_ns=now, reason="recording_disabled",
                                     last_valid_ns=self.log.active.last_valid_ns))
        elif enabled and self.stream.state in CONNECTED:
            self.attach(now)
        elif not enabled:
            self.disabled_before_attach = True
            self.pending.clear()
            self.episode_anchored = False

    def sync(self, state, *, handy, window=None, edge_context=None, handy_motion=None):
        current = self.run
        if current is None or current.game_id != state["id"]:
            return
        signature = {key: state.get(key) for key in ("phase", "bpm", "event", "pattern", "auto_confirm")}
        signature["handy"] = handy
        if handy_motion is not None:
            signature["handy_motion"] = handy_motion
        signature["episode_id"] = self.episode_id if self.episode_anchored else None
        if state["phase"] == "edge_ready":
            signature["edge_context"] = edge_context
        if self.live_phase != state["phase"]:
            if state["phase"] == "paused" and self.observer is not None:
                self.observer.reset()
            for detector in self.detectors.values():
                detector.phase_changed(state["phase"])
        self.live_phase, self.live_window = state["phase"], window
        at = perf_counter_ns()
        if self.enabled and signature != self.snapshot:
            self.snapshot = signature
            self.append(dict(kind="game_state", received_ns=at, game_elapsed=state["elapsed"], **signature))
        if state["phase"] == "finished":
            if self.enabled and self.log.active is not None:
                self.calibration.pending.add(current.game_id)
            self.log.finish(current.game_id, at, state["reason"])
            self.pending.clear()
            self.run = None
            self.observer = None
            self.refill = Refill()

    def transition(self, *, action, command, input_clock, phase, events, effects, received_ns):
        if self.run is None:
            return
        at = perf_counter_ns()
        if self.enabled:
            self.stream.poll(at)
        effect_start = len(events) - len(effects)
        command_episode = None
        for index, event in enumerate(events):
            if event["kind"] not in PRIVATE_EVENTS:
                fields = {key: value for key, value in event.items() if key in JOURNAL_FIELDS}
                row = dict(kind="game_event", received_ns=at, event=fields)
                kind, target = event["kind"], event.get("event")
                own_effect = index >= effect_start
                manual_anchor = own_effect and (
                    (action == "E" and kind == "credited" and target == "edge")
                    or (action == "R" and kind == "ruin_marked")
                    or (action == "O" and (kind == "early_o" or kind == "credited" and target == "full"))
                )
                if manual_anchor and phase not in EPISODE_PHASES:
                    self.episode_id = None
                if target in {"edge", "ruin", "full"} and (
                    kind == "countdown" or self.episode_id is None and (kind == "event_started" or manual_anchor)
                ):
                    self.episode_id = str(uuid4())
                    self.episode_anchored = False
                if (self.enabled and self.episode_id is not None and not self.episode_anchored
                        and target in {"edge", "ruin", "full"}):
                    row["episode_start"] = self.episode_anchored = True
                if self.episode_id is not None and self.episode_anchored:
                    row["episode_id"] = self.episode_id
                    if own_effect:
                        command_episode = self.episode_id
                if kind in {"rest", "finished", "waiting_for_next", "standard_started"}:
                    self.episode_id = None
                    self.episode_anchored = False
                self.append(row)
        if command is None or not self.enabled:
            return
        self.append(dict(
            kind="manual" if action in MANUAL_ACTIONS else "command", received_ns=at,
            command_id=command, action=action, accepted=bool(effects), phase=phase,
            episode_id=command_episode,
            server_received_ns=received_ns, input_clock=input_clock,
            generation=self.stream.generation, quality=self.stream.state,
            baseline_matches=self.stream.baseline_matches,
            profile_revision=self.profiles.get("edge",{}).get("id"),
        ))
