"""Experimental, read-only hypotheses for the future Ruin/Full calibrator."""

from math import isfinite

from .detectors import SECOND

PHASES = {"edge_hold", "ruin_active", "full_active"}


def late_review(rows, parameters):
    reference = parameters.baseline_kpa
    noise = max(parameters.noise_kpa, .01)
    rise = max(parameters.peak_height_kpa, 4*noise)
    sustained_level = max(parameters.threshold_kpa, 6*noise)
    phase = None
    episode = None
    hypotheses, annotations = [], []
    peaks = []
    held_since = None
    high = None
    low = None
    previous = None
    emitted = set()
    generation = None
    for row in rows:
        kind = row["kind"]
        if kind == "outcome_annotation":
            annotations.append({key:row.get(key) for key in
                                ("episode_id","outcome","onset_received_ns")})
        if kind == "game_state":
            next_phase, next_episode = row["phase"], row.get("episode_id")
            if next_phase != phase or next_episode != episode:
                peaks.clear()
                held_since = high = low = previous = None
                emitted.clear()
            phase, episode = next_phase,next_episode
        if kind == "gap" or (kind == "pressure" and row["generation"] != generation):
            peaks.clear()
            held_since = high = low = previous = None
            generation = None if kind == "gap" else row["generation"]
        if kind != "pressure" or phase not in PHASES or row.get("quality") != "fresh":
            continue
        now = row["received_ns"]
        pressure = row["pressure_kpa"]
        if not isfinite(pressure):
            continue
        signal = pressure-reference
        if signal >= sustained_level:
            if held_since is None:
                held_since = now
            if now-held_since >= 700_000_000 and "sustained" not in emitted:
                hypotheses.append({"kind":"sustained","phase":phase,"episode_id":episode,
                                   "onset_interval_ns":[held_since,held_since+100_000_000],"decision_ns":now})
                emitted.add("sustained")
        else:
            held_since = None
        if low is None or signal <= low:
            low = high = signal
        elif signal > high:
            high = signal
        elif high - signal >= max(.04,2*noise) and high-low >= rise:
            peaks = [at for at in peaks if now-at <= 2*SECOND]
            peaks.append(previous if previous is not None else now)
            low = high = signal
            if len(peaks)>=3 and "series" not in emitted:
                hypotheses.append({"kind":"series","phase":phase,"episode_id":episode,
                                   "onset_interval_ns":[max(0,peaks[0]-100_000_000),peaks[0]],"decision_ns":now})
                emitted.add("series")
        previous = now
    return {"hypotheses":hypotheses,"annotations":annotations}
