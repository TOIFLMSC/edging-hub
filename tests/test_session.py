import random

import pytest

from edging_hub.presets import Preset
from edging_hub.schedule import interval_at
from edging_hub.session import Session
from edging_hub.store import Store


def preset(final="ruin", *, edges=0, ruins=2, full=1, interval=3, rest=1, gap=2):
    def event(n):
        return dict(count=[n, n], gap=[gap, gap], rest=[rest, rest])
    return Preset.model_validate(dict(
        duration=[1, 1], interval=[interval, interval], patterns=["steady", "double"],
        warmup_enabled=False, standard_bpm=[30, 30], pattern_seconds={"double": [6, 6]},
        edge=event(edges) | dict(phase=[2, 2], countdown=[1, 1]),
        ruin=event(ruins), full=event(full), denial_enabled=True,
        final={k: 100 if k == final else 0 for k in ("denial", "ruin", "full")},
    ))


def start(tmp_path, p, seed=4):
    db = Store(tmp_path / "games.sqlite")
    return Session.start(p, random.Random(seed), store=db), db


def completions(result):
    return [(e["event"], e["source"]) for e in result["journal"] if e["kind"] == "credited"]


def play_out(game, limit):
    for tick in range(int(game._s.wall), limit + 1):
        state = game.advance(tick)
        if state['phase'] == 'ruin_active':
            state = game.handle(f'play-out-ruin-{tick}', 'confirm_ruin_active', at=tick)
        if state.get('full_confirm_allowed'):
            state = game.handle(f'play-out-full-{tick}', 'confirm_full', at=tick)
        if state['phase'] == 'finished':
            return
    pytest.fail('The session did not finish')


@pytest.mark.parametrize("seed,final,middle", [(1, "full", ["edge", "edge", "ruin", "ruin"]),
                                               (0, "ruin", ["edge", "edge", "full", "ruin"])])
def test_two_ruin_one_full_reserve(tmp_path, seed, final, middle):
    db = Store(tmp_path / "games.sqlite")
    p = preset()
    p.final.full, p.final.ruin = 80, 20
    saved = db.save(p)
    game = Session.start_saved(db, saved["id"], random.Random(seed))
    assert not {"nominal", "targets", "remaining", "final", "due"}.intersection(game.public_state())
    assert db.result(game.id) is None
    play_out(game, 500)
    result = Store(db.path).result(game.id)
    credits = completions(result)
    assert sorted(kind for kind, _ in credits[:-2]) == middle
    assert credits[-2:] == [("edge", "final"), (final, "final")]
    assert result["final"] == final
    assert result["counts"] == {"edge": 3, "ruin": 2, "full": 1}
    assert result["reason"] == "completed"
    assert result["elapsed"] >= 60


def test_manual_consumes_only_available_quota(tmp_path):
    game, db = start(tmp_path, preset(edges=1, interval=50))
    for time, key in [(0, "E"), (2, "E"), (4, "R"), (27, "R"), (38, "O")]:
        game.handle(str(time), key, at=time)
    play_out(game, 500)
    assert completions(db.result(game.id)) == [
        ("edge","manual"), ("edge","manual"), ("edge","manual"), ("ruin","manual"),
        ("edge","manual"), ("ruin","manual"),
        ("full","manual"), ("edge","final"), ("ruin","final"),
    ]


@pytest.mark.parametrize(('kind', 'phase', 'action'), [
    ('ruin', 'ruin_active', 'confirm_ruin_active'), ('full', 'full_active', 'confirm_full'),
])
def test_animation_cue_requires_a_confirmed_outcome(tmp_path, kind, phase, action):
    game, _ = start(tmp_path, preset(kind, ruins=int(kind == 'ruin'), full=int(kind == 'full'), interval=80))
    for tick in range(150):
        state = game.advance(tick)
        if state['phase'] == phase:
            break
        assert 'outcome_cue' not in state
    else:
        pytest.fail('Outcome was not reached')
    assert 'outcome_cue' not in state
    confirmed = game.handle('confirm-outcome', action, at=tick)
    assert confirmed['outcome_cue'] == (kind, 1)
    assert game.handle('confirm-outcome', action, at=tick)['outcome_cue'] == (kind, 1)


def test_credited_premature_o_does_not_trigger_full_animation(tmp_path):
    game, _ = start(tmp_path, preset('ruin', interval=50))
    state = game.handle('early', 'O', at=10)
    assert state['counts']['full'] == 1 and 'outcome_cue' not in state


@pytest.mark.parametrize('full_count', [1, 2])
def test_full_tempo_override_starts_at_reveal_and_cools_down_from_actual_bpm(tmp_path, full_count):
    requested = []
    tempo = 230

    def full_bpm(cap):
        requested.append(cap)
        return tempo

    db = Store(tmp_path / 'wide-full.sqlite3')
    p = preset('full', ruins=0, full=full_count, interval=6)
    p.tempo_percent = 100
    game = Session.start(p, random.Random(4), store=db, max_bpm=380, full_bpm=full_bpm)
    for tick in range(150):
        state = game.advance(tick)
        if state['phase'] == 'full_active':
            break
        assert not requested
    else:
        pytest.fail('Full did not start')
    assert state['bpm'] == 230 and state['tempo_cap'] == 380
    assert requested and set(requested) == {380}
    cooldown = game.handle('confirm-full', 'confirm_full', at=tick)
    assert cooldown['phase'] == 'full_cooldown' and cooldown['bpm'] == 115
    tempo = 380  # Disconnecting Handy after confirmation must not increase the cooldown tempo.
    assert game.advance(tick + 1)['bpm'] == 115


@pytest.mark.parametrize("at", [0, 61])
@pytest.mark.parametrize("answer", ["continue", "end"])
def test_reserved_o_question(tmp_path, at, answer):
    game, db = start(tmp_path, preset("full", interval=80, gap=10))
    game.handle("early", "O", at=at)
    game.handle("again", "O", at=at+1)
    state = game.advance(at+100)
    assert (state["elapsed"], state["phase"], state["bpm"], state["counts"]["full"]) == (at,"question",0,0)
    game.handle("answer", answer, at=at+100)
    play_out(game, at+1000)
    result = db.result(game.id)
    assert sum(e["kind"] == "early_o" for e in result["journal"]) == 1
    if answer == "end":
        assert result["reason"] == "player_stopped" and "final" not in result
    else:
        assert result["final"] == "full" and result["counts"]["full"] == 1
        assert result["elapsed"] >= at + 10


def test_pause_rest_dedup_and_gap(tmp_path):
    game, db = start(tmp_path, preset("denial", edges=2, ruins=0, rest=8, gap=34, interval=12))
    game.handle("e", "E", at=0)
    assert game.advance(3)["phase"] == "rest"
    game.handle("pause", "pause", at=3)
    assert game.advance(6)["elapsed"] == 3
    game.handle("resume", "resume", at=6)
    game.handle("e", "E", at=12)
    game.handle("repeat", "E", at=13, repeat=True)
    game.advance(300)
    result = db.result(game.id)
    assert result["counts"]["edge"] == 3
    assert min(e["time"] for e in result["journal"] if e["kind"] == "countdown") >= 34


@pytest.mark.parametrize("mode", ["stop","continue"])
def test_denial_penalty(tmp_path, mode):
    p = preset("denial", edges=1, ruins=0, full=2)
    p.penalty.mode, p.penalty.seconds = mode, 20
    p.penalty.probability, p.penalty.bonus = 100, {"full"}
    game, db = start(tmp_path, p)
    game.handle("excess", "O")
    game.advance(500)
    result = db.result(game.id)
    assert result["targets"]["full"] == 0
    assert [e for e in completions(result) if e[0] == "full"] == [("full", "manual")]
    if mode == "stop":
        assert result["reason"] == "penalty" and "final" not in result
    else:
        assert result["final"] == "denial" and result["counts"]["edge"] == 2


@pytest.mark.parametrize("gap", [3,12])
def test_fixed_task_interval(tmp_path, gap):
    game, db = start(tmp_path,preset("denial",ruins=0,interval=gap))
    game.advance(100)
    events = [e for e in db.result(game.id)["journal"] if e["kind"] == "temporary_started"]
    times = [e["time"] for e in events]
    assert times[:3] == [gap, gap + (gap + 6), gap + 2 * (gap + 6)]
    assert all(e["seconds"] == 6 and e["pattern"] == "double" for e in events)


def test_gap_shrinks_and_remains_random():
    for elapsed, bounds in [(0,(5,15)),(50,(5,10)),(150,(5,6))]:
        values = {interval_at((5,15),elapsed,100,random.Random(i)) for i in range(150)}
        assert (min(values),max(values)) == bounds


@pytest.mark.parametrize("seed,final", [(0,"ruin"),(1,"full")])
def test_same_saved_preset_manual_trace(tmp_path, seed, final):
    db = Store(tmp_path / "trace.sqlite")
    p = preset(edges=1, interval=12, rest=2, gap=8)
    p.final.full, p.final.ruin = 80, 20
    key = db.save(p)["id"]
    game = Session.start_saved(db, key, random.Random(seed))
    for t, action in [(1,"E"), (4,"R"), (27,"O")]:
        state = game.handle(action, action, at=t)
    if final == "full":
        assert state["phase"] == "question" and state["counts"]["full"] == 0
        game.handle("answer","continue",at=37)
    else:
        assert state["phase"] == "rest" and state["counts"]["full"] == 1
    play_out(game, 250)
    result = db.result(game.id)
    expected = [("edge","manual"),("edge","manual"),("ruin","manual")]
    expected += [("edge","automatic"),("ruin","automatic")] if final == "full" else [("full","manual")]
    assert completions(result) == expected + [("edge", "final"), (final, "final")]
    assert result["elapsed"] >= 60
