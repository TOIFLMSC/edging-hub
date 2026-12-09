from array import array
from math import ceil
from random import Random

import pytest

from edging_hub.audio import Metronome
from edging_hub.live import LiveGame
from edging_hub.presets import Preset
from edging_hub.session import Session
from edging_hub.store import Store


def occupied(meter, when):
    out = bytearray(480 * 4)
    meter.render(out, when, 48000)
    pcm = array("f")
    pcm.frombytes(out)
    return any(abs(sample) > 0.01 for sample in pcm)


@pytest.mark.parametrize("bpm", [90, 180, 360])
def test_track_ticks_use_the_same_seconds_and_mask_as_pcm(bpm):
    meter = Metronome()
    meter.update("three", bpm, "play", 10)
    first = meter.first
    frame = meter.frame(first)
    assert frame["clock"] == pytest.approx(first)
    for ordinal, at, audible in frame["ticks"][:7]:
        assert at == pytest.approx(first + ordinal * 60 / bpm)
        assert bool(audible) is occupied(meter, at)


@pytest.mark.parametrize('scheduled_start', [False, True])
def test_pause_in_a_silent_run_resumes_the_same_beat_mask(scheduled_start):
    meter = Metronome()
    meter.update('three', 60, 'play', 100)
    meter.update('three', 0, 'paused', 102.5)
    meter.update('three', 60, 'play', 110, scheduled_start=scheduled_start)
    ticks = meter.motion_frame(110)['ticks'][:4]
    assert [(ordinal, hit) for ordinal, _, hit in ticks] == [(3, 0), (4, 0), (5, 0), (6, 1)]
    for _, at, hit in ticks:
        assert occupied(meter, at) is bool(hit)


def test_replacing_a_pending_resume_preserves_ordinal_and_beat_mask():
    meter = Metronome()
    meter.update('three', 60, 'play', 100)
    meter.update('three', 0, 'paused', 102.5)
    meter.update('three', 60, 'play', 110, scheduled_start=True)
    meter.update('three', 60, 'play', 111, scheduled_start=True, replace_start=True)
    ticks = meter.motion_frame(111)['ticks'][:4]
    assert [(ordinal, hit) for ordinal, _, hit in ticks] == [(3, 0), (4, 0), (5, 0), (6, 1)]


def test_track_keeps_real_past_tick_times_through_tempo_change_and_pause():
    meter = Metronome()
    meter.update("three", 90, "play", 0)
    first = meter.first
    before = meter.frame(first + 1.1)
    meter.update("steady", 360, "play", first + 1.1)
    boundary = first + 4 / 3
    meter.update("steady", 360, "play", boundary + .1)
    after = meter.frame(boundary + .11)
    assert after["ticks"][:2] == before["ticks"][:2]
    assert [tick[1] for tick in after["ticks"][2:5]] == pytest.approx([boundary + n / 6 for n in range(3)])
    paused_at = boundary + .12
    meter.update("steady", 0, "paused", paused_at)
    frozen = meter.frame(paused_at + 1)
    meter.update("steady", 360, "play", paused_at + 2)
    resumed = meter.frame(paused_at + 2)
    assert frozen["clock"] == pytest.approx(paused_at)
    assert [n for n, _, _ in frozen["ticks"]] == [n for n, _, _ in resumed["ticks"]]
    assert [at - frozen["clock"] for _, at, _ in frozen["ticks"]] == pytest.approx(
        [at - resumed["clock"] for _, at, _ in resumed["ticks"]], abs=2e-6)


def test_public_timeline_excludes_ticks_that_will_be_muted(tmp_path, monkeypatch):
    live = LiveGame(Store(tmp_path / "track-cutoff.db"))
    live.meter.update("edge_hold", 120, "edge_hold", 10, stop_at=11)
    monkeypatch.setattr("edging_hub.live.perf_counter", lambda: 10.9)
    frame = live.view("viewer")["beat"]
    assert frame["ticks"] and all(when < 11 for _, when, _ in frame["ticks"])


def test_late_rest_freezes_at_the_cutoff_instead_of_retaining_a_muted_tick():
    meter = Metronome()
    meter.update("edge_hold", 120, "edge_hold", 10, stop_at=11.075)
    assert not occupied(meter, 11.075)
    meter.update("edge_hold", 0, "rest", 11.10)
    assert meter.frame(11.11)["mask"] == []
    meter.update("steady", 120, "play", 15.10)
    clip = {n: (when, hit) for n, when, hit in meter.frame(15.10)["ticks"]}
    assert clip[2][0] > 15.10


@pytest.mark.parametrize("outcome", ["full", "ruin", "denial"])
def test_final_edge_handoff_hides_audio_cutoff_from_client(tmp_path, outcome, monkeypatch):
    preset = Preset(duration=(1, 1), tempo_percent=100, patterns={"steady"}, denial_enabled=True,
                    final={kind: 100 if kind == outcome else 0 for kind in ("full", "ruin", "denial")})
    preset.edge.enabled = False
    preset.full.enabled = outcome == "full"
    preset.ruin.enabled, preset.ruin.count = outcome == "ruin", (1, 1)
    preset.edge.countdown, preset.edge.phase = (1, 1), (2, 2)
    live = LiveGame(Store(tmp_path / "edge-handoff.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=120)
    for t in (60, 61, 71, 72.99):
        live.sync(game.advance(t), t)
        monkeypatch.setattr("edging_hub.live.perf_counter", lambda: t)
        assert "stop_in" not in live.view("viewer")["beat"]
    assert live.state["phase"] == "edge_hold"
    assert bool(live.meter.frame(73)["mask"]) == (outcome != "denial")


@pytest.mark.parametrize("outcome", ["edge", "ruin", "full"])
def test_intermediate_edge_track_does_not_reveal_the_outcome(tmp_path, outcome, monkeypatch):
    from test_session import preset as session_preset

    p = session_preset("ruin", edges=int(outcome == "edge"), ruins=1 + int(outcome == "ruin"),
                       full=int(outcome == "full"), interval=3)
    p.edge.auto_confirm, p.edge.phase = False, (5, 5)
    live = LiveGame(Store(tmp_path / "intermediate-edge.db"))
    live.game = game = Session.start(p, Random(0), store=live.store, max_bpm=120)
    monkeypatch.setattr(game._rng, "random", lambda: 0.)
    live.sync(game.advance(4), 4)
    live.sync(game.handle("ready", "confirm_edge", at=4), 4)
    live.sync(game.advance(8.5), 8.5)
    monkeypatch.setattr("edging_hub.live.perf_counter", lambda: 8.5)
    frame = live.view("viewer")["beat"]
    assert live.state["task"]["event"] == "edge"
    assert "stop_in" not in frame and any(tick[1] > 9 for tick in frame["ticks"])
    assert bool(live.meter.frame(9)["mask"]) == (outcome != "edge")


def test_denial_cuts_audio_at_auto_confirmation_of_a_zero_length_final_edge(tmp_path):
    preset = Preset(duration=(1, 1), tempo_percent=100, patterns={"steady"}, denial_enabled=True,
                    final={"full": 0, "ruin": 0, "denial": 100})
    preset.edge.enabled = preset.full.enabled = preset.ruin.enabled = False
    preset.edge.countdown, preset.edge.phase = (1, 1), (0, 0)
    live = LiveGame(Store(tmp_path / "zero-edge.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=120)
    for t in (0, 60, 61):
        live.sync(game.advance(t), t)
    live.sync(game.handle("off", "wait_for_e", at=61.1), 61.1)
    live.sync(game.handle("on", "enable_edge_timer", at=61.27), 61.27)
    live.sync(game.advance(71.26), 71.26)
    assert live.state["phase"] == "edge_ready"
    assert live.meter.frame(71.26)["mask"] == [1]
    samples = bytearray(1440 * 4)
    live.meter.render(samples, 71.26, 48000)
    assert not any(samples[480 * 4:])
    assert live.meter.frame(71.28)["mask"] == []
    assert game.advance(71.28)["phase"] == "finished"


@pytest.mark.parametrize("cap", [20, 160])
def test_full_final_sounds_before_and_after_confirmation_then_stops(tmp_path, cap):
    preset = Preset(duration=(1, 1), patterns={"steady"}, final={"full": 100, "ruin": 0, "denial": 0})
    preset.tempo_percent = 100
    preset.edge.enabled = preset.ruin.enabled = False
    preset.edge.countdown, preset.edge.phase = (1, 1), (2, 2)
    live = LiveGame(Store(tmp_path / "final-audio.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=cap)
    live.sync(game.public_state(), 0)
    for t in (73, 83, 98, 103, 109):
        state = game.advance(t)
        assert state["bpm"] == cap
        live.sync(state, t)
        segment = live.meter.timeline.pending or live.meter.timeline.current
        assert live.meter.frame(segment.start)["mask"] == [1]
        assert segment.bpm == state["bpm"]
        assert live.meter.frame(t + .02)["bpm"] == state["bpm"]
        if t == 83:
            first = segment.start - segment.phase_offset * segment.period
            next_beat = first + max(0, ceil((t - first) / segment.period)) * segment.period
            assert next_beat < 98 and occupied(live.meter, next_beat)
    live.sync(game.advance(114), 114)
    assert live.meter.frame(114)["mask"] == [1]
    live.sync(game.handle('done', 'confirm_full', at=115), 115)
    for t, percent in ((115, 50), (120, 25), (126, 5)):
        live.sync(game.advance(t), t)
        assert live.meter.frame(t + .02)["mask"] == [1]
        assert live.meter.frame(t + .02)["bpm"] == max(1, cap * percent // 100)
    assert live.meter.frame(131)["mask"] == []
    assert not occupied(live.meter, 131)


def test_final_tempo_keeps_fractional_position_and_respects_audio_horizon():
    meter = Metronome()
    meter.update("steady", 20, "full_active", 0)
    assert not occupied(meter, 1)
    expected = meter.frame(1.01)["position"]
    meter.update("steady", 5, "full_cooldown", 1)
    assert meter.frame(1.009)["bpm"] == 20
    frame = meter.frame(1.01)
    assert frame["bpm"] == 5 and frame["position"] == pytest.approx(expected)
    beat = 1.01 + (1 - expected) * 12
    assert not occupied(meter, beat - .1)
    assert occupied(meter, beat)


def test_full_final_dac_buffer_stops_at_end_of_confirmed_cooldown(tmp_path):
    preset = Preset(duration=(1, 1), tempo_percent=100, patterns={"steady"},
                    final={"full": 100, "ruin": 0, "denial": 0})
    preset.edge.enabled = preset.ruin.enabled = False
    preset.edge.countdown, preset.edge.phase = (1, 1), (2, 2)
    live = LiveGame(Store(tmp_path / "final-buffer.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=120)
    live.sync(game.public_state(), 0)
    live.sync(game.advance(73), 73)
    for t in (93.29, 98.29, 104.29, 109.27):
        live.sync(game.advance(t), t)
    assert live.meter.frame(109.28)["bpm"] == 120
    assert live.meter.frame(109.30)["mask"] == [1]
    assert 'stop_in' not in live.meter.frame(109.30)
    live.sync(game.handle('done', 'confirm_full', at=109.30), 109.30)
    for t in (114.30, 120.30):
        live.sync(game.advance(t), t)
    assert live.meter.frame(124.30)["stop_in"] == pytest.approx(1.)
    assert live.meter.frame(125.30)["mask"] == []
    samples = bytearray(1440 * 4)
    live.meter.render(samples, 125.30, 48000)
    assert not any(samples)


def test_ruin_dac_and_track_keep_playing_until_manual_credit(tmp_path):
    preset = Preset(duration=(1, 1), tempo_percent=100, patterns={"steady"},
                    final={"full": 0, "ruin": 100, "denial": 0})
    preset.edge.enabled = preset.full.enabled = False
    preset.edge.countdown, preset.edge.phase = (1, 1), (2, 2)
    preset.ruin.count = (1, 1)
    live = LiveGame(Store(tmp_path / "ruin-buffer.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=120)
    live.sync(game.public_state(), 0)
    for t in (73, 83, 92, 101.97):
        live.sync(game.advance(t), t)
    assert live.meter.frame(101.98)["bpm"] == 120
    assert "stop_in" not in live.meter.frame(101.98)
    assert live.meter.frame(102)["mask"] == [1]
    assert game.public_state()["counts"]["ruin"] == 0
    live.sync(game.handle("done", "confirm_ruin_active", at=102), 102)
    assert live.meter.frame(102)["mask"] == []
    assert not occupied(live.meter, 102)
    assert live.state["counts"]["ruin"] == 1


def test_live_countdown_keeps_the_same_tick_times_through_the_ramp(tmp_path):
    preset = Preset(duration=(1, 1), tempo_percent=100, patterns={"steady"},
                    standard_bpm=(90, 90), warmup_seconds=5)
    preset.edge.countdown = (5, 5)
    preset.edge.enabled = preset.ruin.enabled = False
    preset.final.full, preset.final.ruin = 100, 0
    live = LiveGame(Store(tmp_path / "ramp.db"))
    live.game = game = Session.start(preset, Random(0), store=live.store, max_bpm=360)
    live.sync(game.public_state(), 0)
    live.sync(game.advance(5), 5)
    live.sync(game.advance(60), 60)
    before = live.meter.frame(60)
    assert before["bpm"] == 90
    for step in range(1, 121):
        t = 60 + step / 40
        live.sync(game.advance(t), t)
    after = live.meter.frame(63)
    assert after["bpm"] == 360
    scheduled = {ordinal: when for ordinal, when, _ in after["ticks"]}
    for ordinal, when, _ in before["ticks"]:
        if 60 < when < 66:
            assert scheduled[ordinal] == pytest.approx(when, abs=2e-6)
            assert occupied(live.meter, when)
    stamps = [when for _, when, _ in before["ticks"] if 60 < when < 63]
    intervals = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(intervals) > 5
    assert all(a > b for a, b in zip(intervals, intervals[1:]))


def test_edge_tempo_ramp_keeps_visible_mask_history():
    meter = Metronome()
    meter.update("three", 120, "play", 0)
    for step in range(40):
        t = 2.41 + step / 40
        previous = meter.frame(t)["position"]
        meter.update("edge_hold", 96 - step, "edge_hold", t, stop_at=4)
        frame = meter.frame(t)
        assert meter.frame(t + .013)["bpm"] == 96 - step
        assert frame["position"] == pytest.approx(previous)
    assert frame["runs"][0] == (0, (1, 1, 1, 0, 0, 0))
    assert frame["stop_in"] == pytest.approx(4 - t)
    assert meter.frame(4)["mask"] == []


def test_historical_runs_keep_phase_of_a_restarted_mask():
    meter = Metronome()
    meter.update("three", 120, "play", 0)
    start = meter.first
    meter.update("three", 240, "play", start + .6)
    meter.update("three", 240, "play", start + 1.1)
    meter.update("steady", 240, "play", start + 1.3)
    meter.update("steady", 240, "play", start + 1.6)
    assert meter.frame(start + 1.6)["runs"][1] == (2, (1, 1, 1, 0, 0, 0))


@pytest.mark.parametrize("offset", [0, 1e-11, .00001, .00002, .006])
def test_edge_tempo_change_preserves_a_click_that_just_started(offset):
    meter = Metronome()
    meter.update("edge_hold", 60, "edge_hold", 0, stop_at=2)
    beat = meter.first + 1
    reference = Metronome()
    reference.update("edge_hold", 60, "edge_hold", 0, stop_at=2)
    expected = array("f", [0]) * 960
    reference.render(expected, beat - .005, 48000)

    meter.update("edge_hold", 59, "edge_hold", beat + offset, stop_at=2)
    actual = array("f", [0]) * 960
    meter.render(actual, beat - .005, 48000)

    assert any(expected) and actual == expected
    assert meter.frame(beat + .02)["bpm"] == 59


@pytest.mark.parametrize("pattern,mask", [
    ("three", [1,1,1,0,0,0,1]),
    ("four", [1,1,1,1,0,0,0,0,1]),
    ("three_two", [1,1,1,0,0,1]),
    ("descending", [1,1,1,1,0,1,1,1,0,1,1,0,1]),
    ("steady", [1,1,1]), ("double", [1,1,1]), ("triple", [1,1,1]),
    ("relaxed", [1,1,1]), ("acceleration", [1,1,1]),
])
def test_dac_buffer_and_visible_beats_share_clock(pattern, mask):
    m = Metronome()
    m.update(pattern,120,"play",10)
    first = m.first
    for index, audible in enumerate(mask):
        t = first + index * .5
        assert occupied(m,t) == bool(audible)
        assert not occupied(m,t+.1)
        frame = m.frame(t)
        assert frame["position"] == pytest.approx(index)
        assert frame["mask"][index % len(frame["mask"])] == audible


def test_boundary_pause_rest_and_volume():
    m = Metronome()
    m.update("steady",120,"play",0)
    first = m.first
    m.update("double",240,"play",first+.1)
    assert m.frame(first+.4)["bpm"] == 120
    change = first+.5
    assert m.frame(change)["bpm"] == 240
    m.update("double",0,"paused",change+.1)
    frozen = m.frame(change+.1)["position"]
    assert m.frame(5)["position"] == frozen and not occupied(m,5)
    m.update("double",240,"play",5)
    assert m.frame(5)["position"] == pytest.approx(frozen)
    assert occupied(m,5+.16)
    m.volume = 0
    assert not occupied(m,5+.4)
    m.update("double",0,"rest",6)
    assert m.frame(6)["mask"] == [] and not occupied(m,6)


def test_track_keeps_past_mask_and_global_position_at_switch():
    meter = Metronome()
    meter.update("three", 120, "play", 0)
    start = meter.first
    meter.update("descending", 240, "play", start + 2.3)
    change = start + 2.5
    assert meter.frame(change - .01)["next"]["beat"] == 5
    assert [meter.frame(t)["position"] for t in (change - .01, change, change + .01)] == pytest.approx([4.98, 5, 5.04])
    meter.update("descending", 240, "play", change + .04)
    frame = meter.frame(change + .05)
    assert [first for first, _ in frame["runs"]] == [0, 5]
    for n in (3, 4, 5, 8, 9):
        first, mask = next(run for run in reversed(frame["runs"]) if run[0] <= n)
        if n < 5:
            assert not mask[n - first]
        else:
            assert bool(mask[n - first]) == occupied(meter, change + (n - 5) * .25)


def test_live_pattern_change_is_announced_before_the_old_tempo_can_overshoot(tmp_path):
    meter = LiveGame(Store(tmp_path / "live-track.db")).meter
    meter.update("double", 460, "play", 0)
    now = 5.005
    meter.update("three", 115, "play", now)
    preview = meter.frame(now)["next"]

    assert preview["in_seconds"] >= .11
    assert (preview["pattern"], preview["bpm"]) == ("three", 115)
    boundary = now + preview["in_seconds"]
    assert meter.frame(boundary - .01)["position"] < preview["beat"]
    assert meter.frame(boundary + .01)["position"] == pytest.approx(preview["beat"] + .01 * 115 / 60)
    assert occupied(meter, boundary)


def test_slow_beat_does_not_delay_pattern_to_after_the_next_task(tmp_path):
    meter = LiveGame(Store(tmp_path / "slow-track.db")).meter
    meter.update("relaxed", 15, "play", 0)
    meter.update("three", 30, "play", 1)
    preview = meter.frame(1)["next"]

    assert .11 <= preview["in_seconds"] < 1
    assert meter.frame(1.15)["pattern"] == "three"
    assert meter.frame(1.15)["position"] == pytest.approx((1.12 - .08) / 4 + .03 / 2)
    assert occupied(meter, 2.6)


def test_steady_reroll_updates_the_audio_before_a_very_slow_tick(tmp_path):
    p = Preset(duration=(2, 2), interval=(2, 2), standard_bpm=(1, 120), warmup_enabled=False,
               patterns=set(), denial_enabled=True, final={"denial":100,"full":0,"ruin":0})
    p.edge.enabled = p.ruin.enabled = False
    live = LiveGame(Store(tmp_path / "steady-reroll.db"))
    live.game = game = Session.start(p, Random(300), store=live.store)
    live.sync(game.public_state(), 0)
    assert live.meter.frame(.1)["bpm"] == 1
    for t in (2, 4, 6):
        state = game.advance(t)
        live.sync(state, t)
        assert state["bpm"] > 1
        assert live.meter.frame(t+.65)["bpm"] == state["bpm"]


def test_warmup_gives_way_at_its_deadline_without_the_pattern_preview_delay(tmp_path):
    p = Preset(patterns={"triple"}, interval=(9, 9), tempo_percent=100, warmup_seconds=5,
               standard_bpm=(48, 48))
    live = LiveGame(Store(tmp_path / "warmup.db"))
    live.game = game = Session.start(p, Random(0), store=live.store, max_bpm=192)
    live.sync(game.public_state(), 0)
    before = live.meter.frame(5)["position"]
    live.sync(game.advance(5), 5)

    frame = live.meter.frame(5)
    assert (frame["pattern"], frame["bpm"]) == ("steady", 48)
    assert frame["position"] == pytest.approx(before)
    assert occupied(live.meter, 5.08)


def test_edge_countdown_ramps_without_waiting_for_a_slow_base_beat():
    meter = Metronome()
    meter.update("relaxed", 15, "play", 0)
    meter.update("edge_approach", 60, "countdown", 1)

    assert meter.frame(1)["pattern"] == "edge_approach"
    assert meter.frame(1)["position"] == pytest.approx(.23)
    assert occupied(meter, 1.77)


def test_rendered_quiet_beat_cannot_be_relabelled_as_a_hit():
    meter = Metronome()
    meter.update("three", 120, "play", 0)
    quiet = meter.first + 1.5
    assert not occupied(meter, quiet - .002)
    meter.update("steady", 120, "play", quiet - .001)
    assert meter.frame(quiet)["pattern"] == "three"
    assert meter.frame(quiet)["next"]["beat"] == 4
    switch = quiet + .5
    assert occupied(meter, switch - .002)
    meter.update("three", 120, "play", switch - .001)
    assert meter.frame(switch)["pattern"] == "steady"


def test_resume_preserves_position_until_committed_silence_has_played():
    meter = Metronome()
    meter.update("steady", 120, "play", 0)
    meter.update("steady", 0, "paused", .575)
    frozen = meter.frame(.575)["position"]
    silent = bytearray(960 * 4)
    meter.render(silent, 1, 48000)
    assert not any(silent)
    meter.update("steady", 120, "play", 1)
    assert meter.frame(1)["delay"] == pytest.approx(.02)
    assert meter.frame(1.005)["position"] == pytest.approx(frozen)
    assert meter.frame(1.025)["position"] == pytest.approx(1)
    assert occupied(meter, 1.025)


def test_pause_does_not_replay_a_hit_already_queued_before_freeze():
    meter = Metronome()
    meter.update("steady", 120, "play", 0)
    assert occupied(meter, .576)
    meter.update("steady", 0, "paused", .575)
    assert meter.frame(.575)["position"] > 1
    meter.update("steady", 120, "play", 2)
    assert not occupied(meter, 2)
    assert occupied(meter, 2.494)


def test_acceleration_updates_audio_in_cap_based_steps_without_beat_reset(tmp_path):
    p = Preset(patterns={"relaxed","acceleration"}, interval=(4,4), denial_enabled=True,
               warmup_enabled=False, standard_bpm=(30, 30),
               pattern_seconds={"relaxed": (3, 3), "acceleration": (19, 19)},
               final={"denial":100,"full":0,"ruin":0})
    p.edge.enabled = p.ruin.enabled = p.full.enabled = False
    live = LiveGame(Store(tmp_path/"audio.db"))
    for seed in range(12):
        game = Session.start(p, Random(seed), store=live.store)
        if game.advance(4)["pattern"] == "relaxed" and game.advance(11)["pattern"] == "acceleration":
            break
    assert game.advance(11)["pattern"] == "acceleration"
    live.game = game = Session.start(p, Random(seed), store=live.store)
    live.sync(game.public_state(),0)
    changes = []
    last = None
    for step in range(1,1200):
        t = step/40
        live.sync(game.advance(t),t)
        segment = live.meter.timeline.segment(t)
        signature = (segment.pattern,segment.bpm)
        if signature != last:
            changes.append(signature)
            last = signature
        pending = live.meter.timeline.pending
        if pending and pending.pattern == segment.pattern == "acceleration":
            assert pending.position(pending.start) == pytest.approx(segment.position(pending.start))
        if signature == ("acceleration", 120):
            break
    assert changes[:3] == [("steady",30),("relaxed",15),("steady",30)]
    assert changes[3:] == [("acceleration",bpm) for bpm in range(6,121,6)]
