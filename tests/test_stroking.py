from random import Random

import pytest

from edging_hub.audio import Metronome
from edging_hub.dialogue import CATALOG
from edging_hub.live import LiveGame
from edging_hub.presets import Preset
from edging_hub.session import Session
from edging_hub.store import Store

from test_session import preset


def test_old_presets_load_and_weight_zero_disables_a_pattern():
    old = Preset(name="Legacy", patterns={"steady", "three", "double"})
    old.stroking.weights = {"three": 0}
    assert old.stroking.weights["three"] == 0
    assert old.stroking.weights.get("double", 100) == 100


def match(tmp_path, pattern, **stroking):
    config = preset("denial", ruins=0, full=0, interval=1)
    data = config.model_dump() | {"patterns": {pattern}, "stroking": stroking}
    return Session.start(Preset.model_validate(data), Random(1), store=Store(tmp_path / "game.db"), max_bpm=120)


def test_custom_and_cluster_patterns_use_the_same_audio_mask(tmp_path):
    for pattern, options, expected in [
        ("custom", {"custom": [{"name": "Swing", "beats": "10110"}]}, [1, 0, 1, 1, 0]),
        ("cluster", {"cluster_sets": (2, 2), "cluster_reps": (3, 3)}, [1, 1, 1, 0, 0, 0]),
    ]:
        game = match(tmp_path, pattern, **options)
        state = game.advance(1)
        meter = Metronome()
        meter.update(state["pattern"], state["bpm"], state["phase"], 1)
        mask = meter.frame(1.5)["mask"]
        assert mask == expected


def test_single_fast_cluster_sounds_after_switching_from_base_tempo(tmp_path):
    config = preset("denial", ruins=0, full=0, interval=1)
    config.patterns = {"cluster"}
    config.tempo_percent = 100
    config.standard_bpm = (90, 90)
    config.stroking.cluster_sets = config.stroking.cluster_reps = (1, 1)
    live = LiveGame(Store(tmp_path / "one-cluster.db"))
    live.game = game = Session.start(config, Random(1), store=live.store, max_bpm=360)
    traces = []
    for step in range(24):
        t = step * .08
        live.sync(game.advance(t), t)
        traces.append((t, live.meter.frame(t)))
    assert any(frame.get("pattern") == "cluster:1000" and frame["bpm"] == 360 for _, frame in traces)


def test_random_beat_alternates_a_pair_of_tempos_with_regular_ticks(tmp_path):
    game = match(tmp_path, "random")
    first, second, third = (game.advance(time) for time in (1, 3, 5))
    assert first["pattern"] == second["pattern"] == third["pattern"] == "random"
    assert first["bpm"] == third["bpm"] > second["bpm"]


def test_teasing_uses_forty_percent_of_starting_tempo(tmp_path):
    game = match(tmp_path, "teasing")
    assert game.advance(1)["bpm"] == 12


@pytest.mark.parametrize(("delta", "variant"), [
    (3, "little faster"), (12, "faster"), (-3, "little slower"), (-12, "slower"),
])
def test_tempo_dialogue_matches_the_change(tmp_path, monkeypatch, delta, variant):
    game = match(tmp_path, "tempo", tempo_deviation=100)
    # The only nonfixed draw in the block is the offset from base BPM.
    monkeypatch.setattr(game._rng, "randint", lambda low, high: delta if low < 0 else high)
    state = game.advance(1)
    assert state["dialogue"]["trigger"] == "tempo_change"
    assert state["dialogue"]["id"] in {line["id"] for line in CATALOG["Stroke tempo " + variant]}


def test_red_green_phases_follow_ranges_and_freeze_on_pause(tmp_path):
    game = match(tmp_path, "red_green", light_cycles=(2, 2), green_seconds=(3, 3), red_seconds=(2, 2))
    assert game.advance(1)["pattern"] == "red_light"
    assert game.public_state()["bpm"] == 0
    game.handle("pause", "pause", at=2)
    game.advance(12)
    game.handle("resume", "resume", at=12)
    assert game.advance(12.99)["pattern"] == "red_light"
    green = game.advance(13)
    assert green["pattern"] == "green_light" and green["bpm"] == green["tempo_cap"]
    assert game.advance(16)["pattern"] == "red_light"
    assert game.advance(18)["pattern"] == "green_light"
    assert game.advance(21)["pattern"] == "steady"


def test_last_green_light_keeps_audio_and_track_running(tmp_path):
    game = match(tmp_path, "red_green", light_cycles=(1, 1), green_seconds=(3, 3), red_seconds=(2, 2))
    live = LiveGame(game._store)
    live.game = game
    live.sync(game.advance(1), 1)
    assert live.meter.frame(2)["bpm"] == 0
    green = live.sync(game.advance(3), 3)
    assert green["pattern"] == "green_light"
    assert live.meter.frame(3.2)["bpm"] == green["tempo_cap"]
    assert any(tick[2] for tick in live.meter.frame(3.2)["ticks"])
    assert live.meter.frame(5.9)["bpm"] == green["tempo_cap"]


def test_acceleration_uses_five_percent_steps_over_task_duration(tmp_path):
    game = match(tmp_path, "acceleration")
    assert game.advance(1)["bpm"] == round(game.public_state()["tempo_cap"] * .05)
    duration = game._s.temporary_until - 1
    assert game.advance(1 + duration * .06)["bpm"] == round(game.public_state()["tempo_cap"] * .10)
    assert game.advance(1 + duration * .975)["bpm"] == game.public_state()["tempo_cap"]
    assert game.advance(1 + duration)["pattern"] == "steady"


def test_one_second_acceleration_reaches_the_live_metronome(tmp_path):
    config = preset("denial", ruins=0, full=0, interval=1)
    config.patterns = {"acceleration"}
    config.pattern_seconds = {"acceleration": (1, 1)}
    config.standard_bpm = (90, 90)
    config.tempo_percent = 100
    live = LiveGame(Store(tmp_path / "short-acceleration.db"))
    live.game = game = Session.start(config, Random(1), store=live.store, max_bpm=360)
    frames = []
    for step in range(81):
        t = step * .025
        live.sync(game.advance(t), t)
        frames.append(live.meter.frame(t))
    accelerated = [frame["bpm"] for frame in frames if frame.get("pattern") == "acceleration"]
    assert min(accelerated) == 18
    assert max(accelerated) == 360


def test_lube_waits_without_bpm_or_timer_and_never_credits_twice(tmp_path, monkeypatch):
    game = match(tmp_path, "steady", lube={"enabled": True, "weight": 100, "gap": 20})
    monkeypatch.setattr(game._rng, "random", lambda: 0.)
    waiting = game.advance(1)
    assert waiting["phase"] == "lube" and waiting["bpm"] == 0 and "seconds_left" not in waiting
    assert game.advance(10)["phase"] == "lube"
    game.handle("yes", "confirm_lube", at=10)
    assert game.handle("again", "confirm_lube", at=11)["phase"] == "play"
    assert game.advance(29)["phase"] == "play"
    assert game.advance(30)["phase"] == "lube"
    game.handle("end", "stop_session", at=31)
    journal = game._store.result(game.id)["journal"]
    assert sum(e["kind"] == "lube_confirmed" for e in journal) == 1


def test_penalty_draws_use_configured_patterns_weights_and_duration(tmp_path):
    config = preset("denial", ruins=0, full=0, interval=1, rest=0)
    config.penalty.mode, config.penalty.patterns = "continue", (2, 2)
    config = Preset.model_validate(config.model_dump() | {
        "patterns": {"custom", "double"},
        "pattern_seconds": {"custom": (2, 2)},
        "stroking": {"weights": {"double": 0}, "custom": [{"name": "Swing", "beats": "101"}]},
    })
    db = Store(tmp_path / "penalty.db")
    game = Session.start(config, Random(1), store=db)
    game.handle("early", "O", at=0)
    assert game.advance(1)["pattern"] == "custom:101"
    assert game.advance(2.9)["pattern"] == "custom:101"
    assert game.advance(3)["pattern"] == "steady"
    assert game.advance(4)["pattern"] == "custom:101"
    game.handle("stop", "stop_session", at=4)
    source = [e for e in db.result(game.id)["journal"] if e["kind"] == "pattern" and e.get("source") == "penalty"]
    assert [e["pattern"] for e in source] == ["custom", "custom"]
