from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import sqlite3

import pytest

from test_session import completions, play_out, preset, start


def test_edge_auto_confirm_is_shared_by_every_edge_in_one_session(tmp_path, monkeypatch):
    p = preset('denial', edges=2, ruins=0, full=0, interval=80, rest=0, gap=0)
    p.patterns = {'steady'}
    game, _ = start(tmp_path, p)
    monkeypatch.setattr(game._rng, 'random', lambda: 0.)
    first = game.advance(81)
    assert first['phase'] == 'edge_ready' and first['seconds_left'] == 10
    off = game.handle('off', 'wait_for_e', at=82)
    assert 'seconds_left' not in off
    assert game.advance(100)['phase'] == 'edge_ready'
    game.handle('first-yes', 'confirm_edge', at=100)

    second = game.advance(183)
    assert second['phase'] == 'edge_ready' and 'seconds_left' not in second
    assert game.advance(198)['phase'] == 'edge_ready'
    on = game.handle('on', 'enable_edge_timer', at=198)
    assert on['auto_confirm'] and on['seconds_left'] == 10
    assert game.advance(208)['phase'] == 'edge_hold'

    final_edge = game.advance(211)
    assert final_edge['phase'] == 'edge_ready' and final_edge['seconds_left'] == 10
    assert final_edge['auto_confirm'] and final_edge['actions'] == ['pause']
    assert game.advance(223)['phase'] == 'finished'

    p.edge.auto_confirm = False
    another, _ = start(tmp_path, p)
    monkeypatch.setattr(another._rng, 'random', lambda: 0.)
    reset = another.advance(81)
    assert reset['phase'] == 'edge_ready' and not reset['auto_confirm']


def test_scheduled_ruin_reveals_outcome_after_incidental_edge(tmp_path):
    p = preset('denial', ruins=1, full=0, interval=80, gap=30)
    p.edge.enabled = p.edge.auto_confirm = False
    game, db = start(tmp_path, p)
    approach = game.advance(80)
    assert (approach['phase'], approach['task']['event']) == ('countdown', 'edge')
    assert game.advance(81)['phase'] == 'edge_ready'
    hold = game.handle('edge-yes', 'confirm_edge', at=85)
    assert (hold['phase'], hold['counts']['edge']) == ('edge_hold', 0)
    ready = game.advance(87)
    assert (ready['phase'], ready['bpm'], ready['counts']) == (
        'ruin_active', ready['tempo_cap'], {'edge': 1, 'ruin': 0, 'full': 0})
    assert ready['task'] == {'phase': 'ruin_active', 'event': 'ruin'}
    assert 'auto_confirm' not in ready and 'seconds_left' not in ready
    assert game.advance(147)['counts']['ruin'] == 0
    rest = game.handle('ruin-yes', 'confirm_ruin_active', at=148)
    assert (rest['phase'], rest['counts']['ruin']) == ('rest', 1)
    assert game.advance(400)['phase'] == 'edge_ready'
    game.handle('final-edge-yes', 'confirm_edge', at=400)
    game.advance(402)
    assert completions(db.result(game.id)) == [('edge', 'automatic'), ('ruin', 'automatic'), ('edge', 'final')]


def test_manual_r_does_not_repeat_a_scheduled_ruin_lead_in_credit(tmp_path):
    game, _ = start(tmp_path, preset('denial', ruins=1, full=0, interval=80, gap=30))
    assert game.advance(112)['phase'] == 'ruin_active'
    state = game.handle('manual-r', 'R', at=113)
    assert (state['phase'], state['counts']) == ('rest', {'edge': 1, 'ruin': 1, 'full': 0})


def test_scheduled_full_starts_with_edge_and_only_reveals_after_hold(tmp_path):
    p = preset('full', ruins=0, full=2, interval=80, rest=10)
    p.edge.auto_confirm = False
    game, db = start(tmp_path, p)
    approach = game.advance(80)
    assert (approach['phase'], approach['task']['event']) == ('countdown', 'edge')
    assert approach['dialogue']['trigger'] == 'outcome_anticipation'
    assert game.advance(81)['phase'] == 'edge_ready'
    hold = game.handle('edge-ok', 'confirm_edge', at=82)
    assert hold['phase'] == 'edge_hold' and hold['bpm'] == round(hold['tempo_cap'] * .8)
    assert game.advance(83)['bpm'] == round(hold['tempo_cap'] * .6)
    ready = game.advance(84)
    assert ready['full_confirm_allowed'] and ready['bpm'] == ready['tempo_cap']
    assert ready['task']['event'] == 'full' and ready['counts'] == {'edge': 1, 'ruin': 0, 'full': 0}
    assert game.advance(145)['bpm'] == ready['bpm']
    confirmed = game.handle('full-ok', 'confirm_full', at=145)
    assert confirmed['bpm'] == ready['tempo_cap'] // 2 and confirmed['counts']['full'] == 1
    assert game.advance(161)['phase'] == 'rest' and game.advance(170)['bpm'] == 0
    assert game.advance(171)['phase'] == 'countdown'
    assert game.advance(172)['phase'] == 'edge_ready'
    game.handle('final-edge-ok', 'confirm_edge', at=172)
    finale = game.advance(174)
    assert finale['full_confirm_allowed'] and finale['actions'] == ['pause']
    game.handle('final-ok', 'confirm_full', at=174)
    game.advance(190)
    result = db.result(game.id)
    assert completions(result) == [('edge', 'automatic'), ('full', 'automatic'),
                                   ('edge', 'final'), ('full', 'final')]
    assert sum(e.get('trigger') == 'outcome_anticipation' for e in result['journal']) == 2


def test_final_full_keeps_tempo_until_confirmation_then_slows(tmp_path):
    game, db = start(tmp_path, preset('full', ruins=0, full=1, interval=80))
    assert not game.handle('early', 'confirm_full', at=72.9).get('full_confirm_allowed')
    at_reveal = game.advance(73)
    assert at_reveal['full_confirm_allowed'] and 'seconds_left' not in at_reveal
    paused = game.handle('pause', 'pause', at=73)
    assert paused['bpm'] == 0 and not paused['full_confirm_allowed']
    assert game.handle('paused-confirm', 'confirm_full', at=120)['counts']['full'] == 0
    game.handle('resume', 'resume', at=120)
    waiting = game.advance(180)
    assert (waiting['phase'], waiting['bpm'], waiting['counts']['full']) == ('full_active', 120, 0)
    assert db.result(game.id) is None
    cooldown = game.handle('done', 'confirm_full', at=181)
    assert (cooldown['phase'], cooldown['bpm'], cooldown['counts']['full']) == ('full_cooldown', 60, 1)
    assert not cooldown.get('full_confirm_allowed')
    assert game.handle('again', 'confirm_full', at=182)['counts']['full'] == 1
    assert game.advance(187)['bpm'] == 30
    assert game.advance(193)['bpm'] == 6
    assert game.advance(197)['phase'] == 'finished'
    assert completions(db.result(game.id)) == [('edge', 'final'), ('full', 'final')]

def test_intermediate_full_supports_autoconfirming_its_edge_only(tmp_path):
    game, _ = start(tmp_path, preset('full', ruins=0, full=2, interval=80, rest=10))
    assert game.advance(81)['phase'] == 'edge_ready'
    assert game.advance(91)['phase'] == 'edge_hold'
    waiting = game.advance(93)
    assert waiting['full_confirm_allowed'] and waiting['counts']['full'] == 0
    assert 'O' not in waiting['actions']
    assert game.advance(150)['bpm'] == waiting['tempo_cap']
    assert game.advance(150)['counts']['full'] == 0

def test_bonus_full_keeps_beats_after_penalty_deadline(tmp_path):
    p = preset('ruin', ruins=1, full=0, interval=1, rest=0, gap=0)
    p.penalty.mode, p.penalty.seconds, p.penalty.patterns = 'continue', 20, (0, 0)
    p.penalty.probability, p.penalty.bonus = 100, {'full'}
    game, db = start(tmp_path, p)
    game.handle('early-o', 'O', at=0)
    assert not game.advance(13.9).get('full_confirm_allowed')
    assert game.advance(14)['full_confirm_allowed']
    waiting = game.advance(40)
    assert waiting['full_confirm_allowed'] and waiting['bpm'] > 0
    assert not waiting.get('penalty') and waiting['counts']['full'] == 1
    game.handle('bonus-confirm', 'confirm_full', at=41)
    play_out(game, 160)
    assert ('full', 'penalty') in completions(db.result(game.id))


@pytest.mark.parametrize(("final", "first_phase"), [
    ("full", "full_active"), ("ruin", "ruin_active"), ("denial", "finished"),
])
def test_final_has_an_extra_edge_and_protects_the_reserved_outcome(tmp_path, final, first_phase):
    p = preset(final, edges=0, ruins=int(final == "ruin"), full=int(final == "full"), interval=80, rest=20)
    p.edge.enabled = False
    p.edge.auto_confirm = False
    game, db = start(tmp_path, p)

    countdown = game.advance(60)
    assert (countdown["phase"], countdown["actions"], countdown["counts"]["edge"]) == ("countdown", ["pause"], 0)
    for key in ("E", "R", "O"):
        assert game.handle(f"countdown-{key}", key, at=60.5)["phase"] == "countdown"
    ready = game.advance(61)
    assert ready["phase"] == "edge_ready" and ready["edge_confirm_allowed"]
    assert game.advance(70)["phase"] == "edge_ready"
    for key in ("E", "R", "O"):
        assert game.handle(f"ready-{key}", key, at=70)["phase"] == "edge_ready"
    hold = game.handle("context-yes", "confirm_edge", at=70)
    assert (hold["phase"], hold["actions"], hold["counts"]["edge"]) == ("edge_hold", ["pause"], 0)
    assert game.handle("pause", "pause", at=71)["actions"] == ["resume"]
    assert game.advance(90)["counts"]["edge"] == 0
    game.handle("resume", "resume", at=90)
    ready_for_final = game.advance(91)
    assert (ready_for_final["phase"], ready_for_final["counts"]["edge"]) == (first_phase, 1)
    if final != "denial":
        assert ready_for_final["actions"] == ["pause"]
        for key in ("E", "R", "O"):
            assert game.handle(f"outcome-{key}", key, at=92)["phase"] == first_phase
    play_out(game, 200)
    result = db.result(game.id)
    expected = [("edge", "final")]
    if final != "denial":
        expected.append((final, "final"))
    assert result["final"] == final and completions(result) == expected
    credits = [e for e in result["journal"] if e["kind"] == "credited"]
    assert credits[0]["time"] == next(e["time"] for e in result["journal"] if e["kind"] == "final_started")


def test_final_edge_waits_for_the_gap_after_an_ordinary_edge(tmp_path):
    p = preset("denial", edges=1, ruins=0, full=0, interval=80, rest=1, gap=30)
    game, db = start(tmp_path, p)

    assert game.advance(93)["counts"]["edge"] == 1
    assert game.advance(122)["phase"] == "play"
    assert game.advance(123)["phase"] == "countdown"
    game.advance(200)
    assert completions(db.result(game.id)) == [("edge", "automatic"), ("edge", "final")]


@pytest.mark.parametrize(("final", "start_at", "source"), [
    ("denial", 93, "automatic"), ("ruin", 73, "final"),
])
def test_ruin_waits_for_manual_confirmation_then_rests(tmp_path, final, start_at, source):
    game, db = start(tmp_path, preset(final, ruins=1, full=0, interval=80, rest=30, gap=60))
    ready = game.advance(start_at)
    assert (ready["phase"], ready["bpm"], ready["counts"]["ruin"]) == ("ruin_active", ready["tempo_cap"], 0)
    active = game.advance(start_at + 19)
    assert (active["phase"], active["bpm"], active["counts"]["ruin"]) == ("ruin_active", ready["tempo_cap"], 0)
    assert "seconds_left" not in active and "auto_confirm" not in active
    credited = game.handle("confirm", "confirm_ruin_active", at=start_at + 29)
    assert (credited["bpm"], credited["counts"]["ruin"]) == (0, 1)
    assert credited["phase"] == ("ruin_final_rest" if source == "final" else "rest")
    assert game.advance(start_at + 36)["phase"] == credited["phase"]
    if source == "final":
        assert game.advance(start_at + 37)["phase"] == "finished"
    game.advance(400)
    edge, ruin = ("edge", "final"), ("ruin", source)
    assert completions(db.result(game.id)) == ([edge, ruin] if source == "final" else [("edge", source), ruin, edge])


def test_manual_ruin_before_first_edge_is_silent_and_keeps_edge_quota(tmp_path):
    game, db = start(tmp_path, preset("denial", edges=1, ruins=0, full=0, interval=80, rest=30, gap=60))
    stopped = game.handle("r", "R", at=2)
    assert stopped["bpm"] == 0
    assert stopped["counts"] == {"edge": 0, "ruin": 0, "full": 0}
    assert not {"pause", "E", "R", "O"}.intersection(stopped["actions"])
    game.handle("unavailable-pause", "pause", at=3)
    unlocked = game.advance(28)
    assert unlocked["bpm"] == 0
    assert unlocked["counts"] == {"edge": 1, "ruin": 1, "full": 0}
    assert {"pause", "E", "R", "O"}.issubset(unlocked["actions"])
    game.advance(400)
    result = db.result(game.id)
    assert completions(result) == [("edge", "manual"), ("ruin", "manual"), ("edge", "automatic"), ("edge", "final")]
    assert result["final"] == "denial"


def test_ruin_confirmation_is_phase_specific_and_ignores_paused_answer(tmp_path):
    game, db = start(tmp_path, preset("ruin", ruins=1, full=0, interval=80))
    assert game.handle("too-early", "confirm_ruin_active", at=72)["phase"] == "edge_hold"
    assert game.advance(120)["phase"] == "ruin_active"
    paused = game.handle("pause", "pause", at=120)
    assert paused["actions"] == ["resume"] and paused["bpm"] == 0
    assert game.handle("paused-answer", "confirm_ruin_active", at=149)["counts"]["ruin"] == 0
    game.handle("resume", "resume", at=150)
    after = game.handle("done", "confirm_ruin_active", at=150)
    assert (after["bpm"], after["phase"], after["counts"]["ruin"]) == (0, "ruin_final_rest", 1)
    game.handle("done-again", "confirm_ruin_active", at=151)
    game.advance(158)
    log = db.result(game.id)["journal"]
    assert [e["confirmation"] for e in log if e["kind"] == "ruin_confirmed"] == ["manual"]
    assert completions(db.result(game.id)) == [("edge", "final"), ("ruin", "final")]


def test_manual_edge_lead_in_goes_directly_to_manual_ruin_confirmation(tmp_path):
    p = preset("ruin", ruins=1, full=0, interval=80)
    p.edge.enabled = p.edge.auto_confirm = False
    game, db = start(tmp_path, p)
    assert game.advance(61)["phase"] == "edge_ready"
    game.handle("edge-yes", "confirm_edge", at=61)
    assert game.advance(63)["phase"] == "ruin_active"
    assert game.advance(100)["counts"]["ruin"] == 0
    game.handle("ruin-yes", "confirm_ruin_active", at=100)
    game.advance(108)
    assert completions(db.result(game.id)) == [("edge", "final"), ("ruin", "final")]


@pytest.mark.parametrize(("rest", "repeat_at", "after_recovery", "after_next_tick"), [
    (80, 30, 120, 130), (5, 31, 46, 52),
])
def test_repeated_ruin_returns_to_steady_after_recovery(
        tmp_path, rest, repeat_at, after_recovery, after_next_tick):
    p = preset("denial", ruins=1, full=0, rest=rest, interval=300)
    p.duration = (10, 10)
    p.patterns = {"acceleration"}
    game, _ = start(tmp_path, p)
    game.handle("first", "R", at=20)
    game.handle("second", "R", at=repeat_at)
    resumed = game.advance(after_recovery)
    assert resumed["counts"]["ruin"] == 2
    assert (resumed["phase"], resumed["pattern"], resumed["bpm"]) == ("play", "steady", 30)
    assert game.advance(after_next_tick)["bpm"] == 30


def test_edge_prompt_button_obeys_the_same_ruin_lock_as_the_e_key(tmp_path):
    p = preset("denial", ruins=0, full=0, rest=0, interval=1)
    p.edge.phase = (15, 15)
    p.penalty.mode, p.penalty.seconds, p.penalty.patterns = "continue", 120, (0, 0)
    p.penalty.probability, p.penalty.bonus = 100, {"edge"}
    game, _ = start(tmp_path, p)
    game.handle("penalty", "O", at=0)
    game.handle("ruin", "R", at=.1)
    key = game.handle("key", "E", at=14.2)
    assert (key["phase"], key["actions"]) == ("edge_ready", [])
    assert game.handle("button", "confirm_edge", at=14.2)["phase"] == "edge_ready"
    assert game.handle("unlocked", "confirm_edge", at=23)["phase"] == "edge_hold"


@pytest.mark.parametrize(("budget", "credit"), [(13, False), (14, True)])
def test_bonus_ruin_fits_edge_in_budget_and_waits_for_manual_confirmation(tmp_path, budget, credit):
    p = preset("denial", ruins=0, full=0, rest=0, interval=1)
    p.penalty.mode, p.penalty.seconds = "continue", budget
    p.penalty.patterns = (0, 0)
    p.penalty.probability, p.penalty.bonus = 100, {"ruin"}
    game, db = start(tmp_path, p)
    game.handle("penalty", "O", at=0)
    if credit:
        waiting = game.advance(budget + 30)
        assert waiting["phase"] == "ruin_active" and not waiting.get("penalty")
        assert waiting["counts"]["ruin"] == 0
        game.handle("confirm-ruin", "confirm_ruin_active", at=budget + 30)
    game.advance(250)
    result = db.result(game.id)
    assert (("ruin", "penalty") in completions(result)) is credit
    if credit:
        assert any(e["kind"] == "credited" and e["event"] == "ruin" and e["time"] == budget + 30
                   for e in result["journal"])


@pytest.mark.parametrize(("pattern", "bpm"), [("steady", 30), ("double", 60), ("triple", 90), ("relaxed", 15)])
def test_warmup_uses_starting_tempo_before_selected_pattern(tmp_path, pattern, bpm):
    p = preset("denial", ruins=0, interval=12)
    p.warmup_enabled, p.warmup_seconds = True, 5
    p.patterns = {pattern}
    game, _ = start(tmp_path, p)
    opening = game.advance(4)
    assert (opening["phase"], opening["pattern"], opening["bpm"]) == ("warmup", "warmup", 30)
    game.handle("pause", "pause", at=4)
    game.handle("resume", "resume", at=14)
    regular = game.advance(15)
    assert (regular["elapsed"], regular["phase"], regular["pattern"], regular["bpm"]) == (5, "play", "steady", 30)
    temporary = game.advance(27)
    assert (temporary["pattern"],temporary["bpm"]) == (pattern,bpm)


def test_short_task_interval_does_not_shorten_warmup(tmp_path):
    p = preset("denial", ruins=0, interval=1)
    p.patterns, p.warmup_enabled = {"three"}, True
    game, _ = start(tmp_path, p)
    assert game.advance(29.9)["phase"] == "warmup"
    assert game.advance(30)["pattern"] == "steady"
    assert game.advance(31)["pattern"] == "three"


@pytest.mark.parametrize("manual,expected", [("R","ruin"), ("E","edge")])
def test_confirm_or_interrupt_assigned_phase(tmp_path, manual, expected):
    game, db = start(tmp_path, preset("full", ruins=2, rest=0, gap=0))
    for t in range(1, 65):
        view = game.advance(t)
        if view["phase"] == "ruin_active":
            break
    else:
        pytest.fail("No assigned Ruin to confirm")
    game.handle("press", manual, at=t+1)
    play_out(game, 400)
    result = db.result(game.id)
    kind = "confirmed" if manual == "R" else "interrupted"
    assert any(e["kind"] == kind and e["event"] == "ruin" for e in result["journal"])
    assert completions(result).count((expected, "manual")) == 1
    assert result["counts"]["ruin"] == 2


def test_same_tick_after_zero_rest_and_concurrent_retries(tmp_path):
    game, db = start(tmp_path, preset("full", rest=0, gap=0))
    for t in range(1, 110):
        state = game.advance(t)
        if state['phase'] == 'ruin_active':
            break
    else:
        pytest.fail('No active Ruin to complete')
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda _: game.handle("same", "confirm_ruin_active", at=t), range(3)))
    assert game.public_state()["counts"]["ruin"] == 1
    play_out(game, 400)
    assert completions(db.result(game.id)).count(("ruin","automatic")) == 2


def test_transaction_rollback_is_retryable(tmp_path):
    game, db = start(tmp_path, preset())
    with closing(db.connect()) as conn, conn:
        conn.execute("""CREATE TRIGGER refuse_event BEFORE INSERT ON game_events
            BEGIN SELECT RAISE(ABORT, 'test failure after receipt and state'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        game.handle("retry", "R", at=1)
    assert game.public_state()["counts"]["ruin"] == 0
    assert not db.has_command(game.id,"retry")
    with closing(db.connect()) as conn, conn:
        assert conn.execute("SELECT json_extract(state, '$.counts.ruin') FROM games").fetchone() == (0,)
        conn.execute("DROP TRIGGER refuse_event")
    game.handle("retry", "R", at=1)
    play_out(game, 200)
    assert completions(db.result(game.id)).count(("ruin","manual")) == 1


def test_continuation_bonus_obeys_gap_and_single_budget(tmp_path):
    p = preset("denial", edges=1, ruins=0, full=0, rest=1, gap=40)
    p.penalty.mode, p.penalty.seconds = "continue", 85
    p.penalty.patterns = (3,3)
    p.penalty.probability, p.penalty.bonus = 100, {"ruin"}
    game, db = start(tmp_path, p)
    game.handle("r", "R")
    game.handle("o", "O", at=22)
    game.handle("o2", "O", at=25)
    play_out(game, 300)
    result = db.result(game.id)
    log = result["journal"]
    assert sum(e["kind"] == "penalty_started" for e in log) == 1
    assert completions(result).count(("ruin","penalty")) == 1
    bonus = next(e for e in log if e["kind"] == "countdown" and e["source"] == "penalty")
    assert 52 <= bonus["time"] <= 59
    assert result["counts"] == {"edge":4,"ruin":2,"full":2}


def test_two_full_consumes_one_then_prompts_preserving_final_gap(tmp_path):
    game, db = start(tmp_path, preset("full", full=2, ruins=0, rest=1, gap=75))
    game.handle("ordinary","O")
    game.handle("early","O",at=1)
    game.handle("answer","continue",at=100)
    play_out(game, 400)
    result = db.result(game.id)
    assert completions(result) == [("full", "manual"), ("edge", "final"), ("full", "final")]
    assert next(e["time"] for e in result["journal"] if e["kind"]=="final_started") >= 76


def test_overdue_quota_can_start_at_the_next_lottery(tmp_path):
    game, db = start(tmp_path,preset("denial",edges=1,ruins=0,interval=80))
    game.advance(300)
    result = db.result(game.id)
    countdown = next(e for e in result["journal"] if e["kind"]=="countdown")
    assert countdown["time"] == 80
    assert result["final"] == "denial"


def test_final_when_nominal_and_rest_and_type_gap_clear(tmp_path):
    game, db = start(tmp_path, preset("full", ruins=0, interval=100, gap=75, rest=5))
    game.handle("reserved", "O")
    game.handle("yes", "continue")
    assert game.advance(74)["phase"] == "play"
    assert game.advance(75)["phase"] == "countdown"
    assert game.advance(88)["phase"] == "full_active"
    assert game.advance(134)['full_confirm_allowed']
    game.handle('full-complete', 'confirm_full', at=134)
    game.advance(150)
    assert db.result(game.id)["counts"]["full"] == 1


def test_full_final_keeps_bpm_after_auto_confirmation_of_edge(tmp_path):
    game, db = start(tmp_path, preset("full", ruins=0, interval=100))
    ready = game.advance(73)
    assert (ready["phase"], ready["bpm"]) == ("full_active", 120)
    assert ready["counts"]["full"] == 0
    for when in (83, 100, 160):
        state = game.advance(when)
        assert (state["phase"], state["bpm"], state["counts"]["full"]) == ("full_active", 120, 0)
    assert game.handle("full-complete", "confirm_full", at=161)["bpm"] == 60
    assert game.advance(177)["phase"] == "finished"
    assert completions(db.result(game.id)) == [("edge", "final"), ("full", "final")]

def test_full_final_prompt_pause_and_single_manual_confirmation(tmp_path):
    game, db = start(tmp_path, preset("full", ruins=0, interval=100))
    original = game.advance(74)
    game.handle("pause", "pause", at=76)
    paused = game.advance(99)
    assert paused["elapsed"] == 76 and paused["bpm"] == 0
    assert not paused["full_confirm_allowed"]
    assert game.handle("inactive", "confirm_full", at=99)["counts"]["full"] == 0
    resumed = game.handle("resume", "resume", at=100)
    assert resumed["full_confirm_allowed"] and resumed["dialogue"] == original["dialogue"]
    assert game.handle("o", "O", at=100)["counts"]["full"] == 0
    assert game.advance(200)['full_confirm_allowed']
    assert game.handle('full-complete', 'confirm_full', at=200)['counts']['full'] == 1
    assert game.handle('full-complete', 'confirm_full', at=201)['counts']['full'] == 1
    game.advance(216)
    assert completions(db.result(game.id)) == [("edge", "final"), ("full", "final")]

def test_single_acceleration_pattern_restarts_after_standard_block(tmp_path):
    p = preset("denial", ruins=0, interval=1)
    p.patterns = {"acceleration"}
    p.pattern_seconds = {"acceleration": (12, 12)}
    game, _ = start(tmp_path, p)
    assert game.advance(9)["bpm"] == 84
    assert game.advance(13)["pattern"] == "steady"
    assert game.advance(14)["bpm"] == 6


def test_late_retry_advances_timers_with_one_credit(tmp_path):
    game, _ = start(tmp_path, preset(rest=5))
    game.handle("r", "R")
    state = game.handle("r", "R", at=17)
    assert state["elapsed"] == 17 and state["counts"]["ruin"] == 1


def test_automatic_completion_restarts_the_interval_from_standard(tmp_path):
    game, db = start(tmp_path, preset("ruin", ruins=1, full=2, interval=3, rest=0, gap=0), seed=1)
    play_out(game, 300)
    events = db.result(game.id)["journal"]
    full_events = [e for e in events if e["kind"] == "event_started" and e["event"] == "full"]
    assert len(full_events) == 2
    for start_event in full_events:
        end = start_event["time"] + 16
        assert any(e["time"] == end and e["kind"] == "standard_started" for e in events)
        assert any(e["time"] == end and e["kind"] == "interval" and e["due"] == end + 3 for e in events)


def test_acceleration_counts_sounding_time_and_journals_changes(tmp_path):
    p = preset("denial",ruins=0,rest=30)
    p.patterns = {"acceleration"}
    p.pattern_seconds = {"acceleration": (18, 18)}
    game, db = start(tmp_path, p)
    assert game.advance(3)["pattern"] == "acceleration"
    game.handle("e","E",at=5)
    assert game.advance(35)["pattern"] == "steady"
    assert game.advance(38)["pattern"] == "acceleration"
    assert game.advance(46)["bpm"] == 54
    game.advance(200)
    assert any(e["kind"] == "tempo" and e["time"] == pytest.approx(45.2) and e["bpm"] == 54
               for e in db.result(game.id)["journal"])


def test_different_manual_event_at_automatic_boundary_only_credits_once(tmp_path):
    game, db = start(tmp_path, preset("denial",ruins=1,full=0,rest=0,gap=0))
    for t in range(1, 110):
        state = game.advance(t)
        if state['phase'] == 'ruin_active':
            break
    else:
        pytest.fail('No active Ruin to complete')
    game.handle("confirm", "confirm_ruin_active", at=t)
    game.handle("o","O",at=t)
    game.advance(400)
    assert completions(db.result(game.id)) == [("edge", "automatic"), ("ruin", "automatic"), ("edge", "final")]


def test_penalty_deadline_during_long_rest(tmp_path):
    p = preset("denial",ruins=0,interval=3,rest=1)
    p.edge.rest = (50,50)
    p.penalty.mode, p.penalty.seconds, p.penalty.patterns = "continue", 8, (5,5)
    game, db = start(tmp_path,p)
    game.handle("o","O")
    game.handle("e","E",at=2)
    state = game.advance(10)
    assert state["phase"] == "rest" and not state.get("penalty")
    game.advance(300)
    log = db.result(game.id)["journal"]
    assert [e["time"] for e in log if e["kind"]=="penalty_ended"] == [9]
    assert any(e["kind"]=="rest_ended" and e["time"]==52 for e in log)


def scheduled_edge(tmp_path, *, auto=True, hold=6):
    p = preset("denial", edges=1, ruins=0, full=0, rest=3, interval=80)
    p.edge.countdown = (4, 4)
    p.edge.phase = (hold, hold)
    p.edge.auto_confirm = auto
    p.patterns = {"steady"}
    return start(tmp_path, p)


def test_task_progress_tracks_the_active_edge_and_survives_pause(tmp_path):
    game, _ = scheduled_edge(tmp_path)
    assert "task" not in game.advance(79)
    assert game.advance(81.5)["task"] == dict(phase="countdown", event="edge", duration=4, remaining=2.5)
    ready = game.advance(85)
    assert ready["task"] == dict(phase="edge_ready", event="edge", duration=10, remaining=9)
    waiting = game.handle("wait", "wait_for_e", at=85)
    assert waiting["task"] == dict(phase="edge_ready", event="edge")
    game.handle("yes", "E", at=85)
    game.handle("pause", "pause", at=87)
    assert game.advance(200)["task"] == dict(phase="edge_hold", event="edge", duration=6, remaining=4)
    game.handle("resume", "resume", at=200)
    assert game.advance(205)["task"] == dict(phase="rest", duration=3, remaining=2)


def test_full_task_has_no_completion_timer_after_ready(tmp_path):
    game, _ = start(tmp_path, preset("full", ruins=0, interval=100))
    assert game.advance(74)["task"] == dict(phase="full_active", event="full")
    assert game.advance(111)['full_confirm_allowed']
    assert "seconds_left" not in game.handle('complete', 'confirm_full', at=112)

def test_edge_ramp_confirmation_hold_and_rest(tmp_path):
    game, db = scheduled_edge(tmp_path)
    assert game.advance(80)["phase"] == "countdown"
    assert [game.advance(t)["bpm"] for t in (80, 81, 82, 83)] == [30, 60, 90, 120]
    ready = game.advance(84)
    assert (ready["phase"], ready["seconds_left"], ready["counts"]["edge"]) == ("edge_ready", 10, 0)
    game.handle("pause", "pause", at=87)
    assert game.advance(107)["seconds_left"] == 7
    game.handle("resume", "resume", at=107)
    hold = game.advance(114)
    assert (hold["phase"], hold["seconds_left"], hold["counts"]["edge"], hold["bpm"]) == ("edge_hold", 6, 0, 96)
    for action in ("confirm_edge", "E"):
        game.handle(action, action, at=114)
    assert game.advance(117)["bpm"] == 72
    assert game.advance(119.99)["bpm"] == 48
    rest = game.advance(120)
    assert (rest["phase"], rest["counts"]["edge"]) == ("rest", 1)
    assert game.advance(122.9)["bpm"] == 0
    game.advance(200)
    assert completions(db.result(game.id)) == [("edge", "automatic"), ("edge", "final")]
    assert [e["time"] for e in db.result(game.id)["journal"] if e["kind"] == "credited"] == [100, 123]


@pytest.mark.parametrize("preset_auto", [True, False])
def test_edge_can_wait_indefinitely_then_confirm_once(tmp_path, preset_auto):
    game, db = scheduled_edge(tmp_path, auto=preset_auto)
    game.advance(84)
    if preset_auto:
        game.handle("wait", "wait_for_e", at=85)
    ready = game.advance(200)
    assert ready["phase"] == "edge_ready" and "seconds_left" not in ready and ready["bpm"] == 120
    assert game.handle("yes", "confirm_edge", at=200)["phase"] == "edge_hold"
    game.handle("yes", "confirm_edge", at=201)
    game.handle("repeat", "E", at=202)
    assert game.advance(206)["phase"] == "rest"
    final_ready = game.advance(300)
    assert final_ready["phase"] == "edge_ready" and final_ready["auto_confirm"] is False
    game.handle("final-edge-yes", "confirm_edge", at=300)
    game.advance(320)
    assert completions(db.result(game.id)) == [("edge", "manual"), ("edge", "final")]


@pytest.mark.parametrize("key,kind", [("R", "ruin"), ("O", "full")])
@pytest.mark.parametrize("confirmed", [False, True])
def test_edge_interruption_requires_completed_hold_to_credit(tmp_path, confirmed, key, kind):
    game, _ = scheduled_edge(tmp_path)
    game.advance(84)
    if confirmed:
        game.handle("e", "E", at=84)
    state = game.handle("interrupt", key, at=85)
    assert state["phase"] == ("ruin_manual" if key == "R" else "finished")
    assert state["counts"]["edge"] == 0
    assert state["counts"][kind] == int(key == "O")
    if key == "R":
        assert game.advance(97)["counts"] == {"edge": 1, "ruin": 1, "full": 0}


@pytest.mark.parametrize("key,kind", [("R", "ruin"), ("O", "full")])
def test_edge_can_be_interrupted_at_the_start_of_automatic_hold(tmp_path, key, kind):
    game, _ = scheduled_edge(tmp_path)
    assert game.advance(84)["phase"] == "edge_ready"
    state = game.handle("interrupt", key, at=94)
    assert state["phase"] == ("ruin_manual" if key == "R" else "finished")
    assert state["counts"]["edge"] == 0
    assert state["counts"][kind] == int(key == "O")
    if key == "R":
        assert game.advance(106)["counts"] == {"edge": 1, "ruin": 1, "full": 0}


def test_enabling_edge_autoconfirm_restarts_countdown(tmp_path):
    game, _ = scheduled_edge(tmp_path)
    assert game.advance(84)["seconds_left"] == 10
    assert "seconds_left" not in game.handle("off", "wait_for_e", at=85)
    assert game.advance(110)["phase"] == "edge_ready"
    assert game.handle("on", "enable_edge_timer", at=110)["seconds_left"] == 10
    assert game.handle("on-again", "enable_edge_timer", at=113)["seconds_left"] == 7
    assert game.advance(120)["phase"] == "edge_hold"
    assert game.advance(126)["counts"]["edge"] == 1


@pytest.mark.parametrize("initial", [True, False])
def test_edge_autoconfirm_toggle_arriving_during_hold_applies_to_next_edge(tmp_path, initial):
    game, _ = scheduled_edge(tmp_path, auto=initial)
    ready = game.advance(93.98)
    assert ready["phase"] == "edge_ready" and ready["auto_confirm"] is initial
    if not initial:
        game.handle("yes", "confirm_edge", at=94)
    action = "wait_for_e" if initial else "enable_edge_timer"
    hold = game.handle("late-toggle", action, at=94.03)
    assert hold["phase"] == "edge_hold" and hold["seconds_left"] == 6

    final_ready = game.advance(108)
    assert final_ready["phase"] == "edge_ready" and final_ready["auto_confirm"] is not initial
    assert ("seconds_left" in final_ready) is not initial


def test_edge_gap_starts_with_credit_after_hold(tmp_path):
    p = preset("denial", edges=2, ruins=0, full=0, rest=1, gap=30, interval=1)
    p.edge.phase = (15, 15)
    game, db = start(tmp_path, p)
    game.advance(300)
    log = db.result(game.id)["journal"]
    starts = [e["time"] for e in log if e["kind"] == "countdown"]
    credits = [e["time"] for e in log if e["kind"] == "credited"]
    assert len(starts) == len(credits) == 3
    assert starts[1] >= credits[0] + 30
    assert starts[2] >= credits[1] + 30


def test_early_edge_and_zero_hold_are_credited_once(tmp_path):
    game, db = scheduled_edge(tmp_path, hold=0)
    assert game.advance(80)["phase"] == "countdown"
    game.handle("e", "E", at=81)
    assert game.handle("another-press", "E", at=81)["phase"] == "rest"
    game.advance(200)
    assert completions(db.result(game.id)) == [("edge", "manual"), ("edge", "final")]


def test_e_at_ruin_completion_does_not_mark_edge_in_same_tick(tmp_path, monkeypatch):
    p = preset("denial", edges=1, ruins=1, full=0, rest=0, gap=0, interval=1)
    game, _ = start(tmp_path, p, seed=0)
    monkeypatch.setattr(game._rng, "random", lambda: 0.)
    monkeypatch.setattr(game._rng, "choices", lambda *_args, **_kwargs: ["ruin"])
    assert game.advance(1)["event"] == "edge"
    game.handle("ruin-confirm", "confirm_ruin_active", at=43)
    state = game.handle("edge", "E", at=43)
    assert state["phase"] == "ruin_recovery"
    assert state["counts"] == {"edge": 1, "ruin": 1, "full": 0}


@pytest.mark.parametrize("when,accepted", [(3, True), (11, False)])
def test_bonus_edge_confirmation_requires_time_for_full_hold(tmp_path, when, accepted):
    p = preset("denial", edges=0, ruins=0, full=0, rest=0, interval=1)
    p.penalty.mode, p.penalty.seconds = "continue", 12
    p.penalty.probability, p.penalty.bonus = 100, {"edge"}
    p.edge.auto_confirm, p.edge.phase = False, (8, 8)
    game, db = start(tmp_path, p)
    game.handle("penalty", "O", at=0)
    assert game.advance(2)["phase"] == "edge_ready"
    hold = game.handle("yes", "confirm_edge", at=when)
    assert (hold["phase"] == "edge_hold") is accepted
    assert game.advance(12)["phase"] == "play"
    assert game.advance(90)["phase"] == "edge_ready"
    game.handle("final-edge-yes", "confirm_edge", at=90)
    game.advance(100)
    assert db.result(game.id)["counts"]["edge"] == int(accepted) + 1


def test_bonus_edge_timer_at_deadline_can_confirm_a_zero_duration_hold(tmp_path):
    p = preset("denial", edges=0, ruins=0, full=0, rest=0, interval=1)
    p.penalty.mode, p.penalty.seconds = "continue", 12
    p.penalty.probability, p.penalty.bonus = 100, {"edge"}
    p.edge.auto_confirm, p.edge.phase = False, (0, 0)
    game, db = start(tmp_path, p)
    game.handle("penalty", "O", at=0)
    assert game.advance(2)["phase"] == "edge_ready"
    assert game.handle("arm", "enable_edge_timer", at=3)["seconds_left"] == 9
    assert game.advance(12)["counts"]["edge"] == 1
    assert game.advance(90)["phase"] == "finished"
    assert completions(db.result(game.id)) == [("full", "manual"), ("edge", "penalty"), ("edge", "final")]
