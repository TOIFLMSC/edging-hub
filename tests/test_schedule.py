from random import Random
from statistics import mean

import pytest

from edging_hub.presets import Preset
from edging_hub.schedule import key_probability
from edging_hub.session import Session
from edging_hub.store import Store


def session(tmp_path, seed=0, **values):
    preset = Preset.model_validate({
        "duration": [1, 1], "interval": [5, 5], "patterns": ["double"],
        "standard_bpm": [45, 45], "pattern_seconds": {"double": [8, 8]},
        "denial_enabled": True, "final": {"denial": 100, "full": 0, "ruin": 0},
        "edge": {"enabled": False}, "ruin": {"enabled": False},
    } | values)
    store = Store(tmp_path / "schedule.db")
    return Session.start(preset, Random(seed), store=store), store


@pytest.mark.parametrize("enabled,opening", [(False, 0), (True, 12)])
def test_warmup_and_lottery_are_separate_from_pattern_duration(tmp_path, enabled, opening):
    game, store = session(tmp_path, warmup_enabled=enabled, warmup_seconds=12)
    if enabled:
        assert game.advance(opening - .01)["phase"] == "warmup"
    assert game.advance(opening)["pattern"] == "steady"
    assert game.advance(opening + 4.9)["pattern"] == "steady"
    assert game.advance(opening + 5)["pattern"] == "double"
    assert game.advance(opening + 12.9)["pattern"] == "double"
    assert game.advance(opening + 13)["pattern"] == "steady"
    assert game.advance(opening + 18)["pattern"] == "double"
    game.advance(200)
    assert store.result(game.id)["nominal"] == 60


def test_first_lottery_can_draw_ruin_or_a_temporary_pattern(tmp_path):
    phases = set()
    for seed in range(96):
        game, _ = session(tmp_path, seed=seed, warmup_enabled=False,
                          ruin={"count": [1, 1]})
        state = game.advance(5)
        phases.add((state["phase"], state["pattern"]))
        if phases == {("play", "double"), ("countdown", "edge_approach")}:
            break
    assert phases == {("play", "double"), ("countdown", "edge_approach")}


def test_key_chance_increases_with_progress_and_remaining_work():
    chances = [key_probability(t, 360, 30, 60) for t in (30, 120, 240, 360, 400)]
    assert 0 < chances[0] < .1
    assert chances[0] < chances[1] < chances[2] < chances[3] == chances[4] < 1
    assert key_probability(150, 360, 30, 130) > key_probability(150, 360, 30, 30)


def test_key_draws_can_be_consecutive_and_extend_to_finish_the_quota(tmp_path, monkeypatch):
    game, store = session(tmp_path, warmup_enabled=False, patterns=[],
                          edge={"count": [2, 2], "countdown": [0, 0], "phase": [0, 0],
                                "rest": [2, 2], "gap": [7, 7]})
    monkeypatch.setattr(game._rng, "random", lambda: .999 if game._s.time < 55 else 0.)
    game.advance(200)
    result = store.result(game.id)
    edge_starts = [e["time"] for e in result["journal"] if e["kind"] == "countdown"]
    assert edge_starts == [55, 72, 89]
    assert result["final"] == "denial" and result["elapsed"] > result["nominal"]
    assert result["counts"]["edge"] == 3


def test_standard_tempo_is_redrawn_and_biased_by_the_previous_block(tmp_path):
    game, _ = session(tmp_path, standard_bpm=[39, 69])
    samples = {origin: [game._standard_bpm(origin) for _ in range(250)]
               for origin in ("key", None, "temporary")}
    assert all(min(values) >= 39 and max(values) <= 69 and len(set(values)) > 10
               for values in samples.values())
    assert mean(samples["key"]) < mean(samples[None]) < mean(samples["temporary"])
    capped, _ = session(tmp_path, warmup_enabled=False, standard_bpm=[130, 160])
    assert capped.public_state()["bpm"] == capped.public_state()["tempo_cap"] == 120


def test_o_interrupts_warmup_into_penalty_with_a_named_rhythm(tmp_path):
    game, _ = session(tmp_path, warmup_enabled=True, warmup_seconds=30,
                      interval=[20, 20], full={"rest": [1, 1]},
                      penalty={"mode": "continue", "patterns": [2, 2], "seconds": 120})
    assert game.handle("early", "O", at=3)["phase"] == "rest"
    state = game.advance(4)
    assert state["penalty"] and (state["phase"], state["pattern"], state["bpm"]) == ("play", "steady", 45)


def test_o_interrupts_ruin_recovery_before_penalty_restarts_the_temporary_pattern(tmp_path):
    game, _ = session(tmp_path, warmup_enabled=False, standard_bpm=[30, 30], patterns=["triple"],
                      pattern_seconds={"triple": [20, 20]}, ruin={"count": [0, 0], "rest": [5, 5]},
                      full={"rest": [1, 1]},
                      penalty={"mode": "continue", "patterns": [2, 2], "seconds": 120})
    assert game.advance(13)["bpm"] == 90
    game.handle("ruin", "R", at=13)
    assert game.advance(24)["phase"] == "ruin_recovery"
    assert game.handle("early", "O", at=24)["phase"] == "rest"
    recovery = game.advance(25)
    assert recovery["penalty"] and (recovery["pattern"], recovery["bpm"]) == ("steady", 30)
    bonus = game.advance(29)
    assert (bonus["pattern"], bonus["bpm"]) == ("triple", 90)
