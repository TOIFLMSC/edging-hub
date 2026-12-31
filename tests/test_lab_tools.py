import asyncio
from math import cos, tau

import pytest

from edging_hub.diagnostic_metrics import Meter, diagnostic_metric, snapshot
from tools.lab_media import CLIPS
from tools.lab_motion import compare, compare_step, position


def test_diagnostic_scope_bounds_samples_without_crossing_tasks():
    async def check():
        async def record():
            diagnostic_metric("telegram", "ready", "ok", 123)

        outside = asyncio.create_task(record())
        with Meter().bind() as meter:
            await outside
            assert not snapshot()
            await asyncio.create_task(record())
            with Meter().bind():
                assert not snapshot()
                diagnostic_metric("telegram", "unknown", "ok", 400)
                diagnostic_metric("telegram", "ready", "sensitive")
                diagnostic_metric("telegram", "download", "ok", float("nan"))
                assert not snapshot()
            for number in range(300):
                diagnostic_metric("telegram", "ready", "ok", number)
            assert snapshot()['telegram.ready.ok'] == dict(
                count=301, samples=256, p50_ms=171, p95_ms=287, max_ms=299, last_value=0)
        assert not snapshot()
        assert len(meter.snapshot()) == 1

    asyncio.run(check())


def test_long_fixtures_have_distinct_formats_and_no_audio():
    assert {600, 900} <= {c.seconds for c in CLIPS}
    assert len(set(c.name for c in CLIPS)) == len(CLIPS)
    assert all("-an" in c.command(c.name) and "-n" in c.command(c.name) for c in CLIPS)


def test_optical_offset_uses_one_lower_reversal_per_cycle_and_rejects_bad_tracking():
    beats = list(range(0, 5001, 500))
    samples = [[ms, 50 - 30 * cos(tau * (ms-40)/500)] for ms in range(0, 5001, 20)]
    result = compare(samples, beats)
    assert result["usable"] and result["bpm"] == 120
    assert result["matched"] == 9 and result["median_offset_ms"] == 40
    assert not compare([[t, None] for t, _ in samples], beats)["usable"]
    assert not compare([[t, 50] for t, _ in samples], beats)["usable"]
    assert not compare(samples, [t+60000 for t in beats])["usable"]
    assert not compare(samples[::5], beats)["usable"]
    assert compare(samples, [*beats[:5], *beats[6:]])["matched"] == 8


def test_optical_series_limits_each_measurement_to_one_stable_segment():
    beats = list(range(0, 5001, 500))
    samples = [[t, 50 - 30 * cos(tau * (t-40)/500)] for t in range(-5000, 6001, 20)]
    entry = dict(scenario='media', beats_ms=beats)
    report = dict(reports=[dict(scenario='pause', beats_ms=[]),entry])
    assert not compare_step(samples, report, 1)['usable']
    result = compare_step(samples, report, 2)
    assert result['usable'] and result['segments'][0]['median_offset_ms'] == 40
    assert not compare_step(samples[:300]+samples[315:], report, 2)['usable']
    assert not compare_step(samples[:300]+samples[315:], entry)['usable']
    for outside in ([t, None] for t in range(-10000, 0, 20)), (
            [t, 50 - 30 * cos(tau * t/1000)] for t in range(-10000, 0, 20)):
        single = compare_step([*outside, *samples[250:]], entry)
        assert single['usable'] and single['bpm'] == 120 and single['unmatched_reversals'] == 0
    entry['beats_ms'] = beats + [5300,5600,5900]
    assert 'bpm' not in compare_step(samples, entry)
    assert not compare_step(samples, report, 2)['usable']
    with pytest.raises(ValueError):
        compare_step(samples,report,0)


def test_track_bright_sleeve_at_different_exposures_and_reject_ambiguous_positions():
    np = pytest.importorskip('numpy')
    pytest.importorskip('cv2')
    narrow = np.full((100,400,3),25,dtype='uint8')
    narrow[35:65,192:208] = 245
    assert position(narrow,(50,50,350,50),16,carriage=True) == pytest.approx(50,abs=.5)
    axis = (20,60,220,60)
    image = np.full((120,240,3),30,dtype='uint8')
    for level in (110,245):
        image[44:77,66:95] = level
        assert position(image,axis,28,carriage=True) == pytest.approx(30,abs=.5)
    image[44:77,146:175] = 220
    assert position(image,axis,28,carriage=True) is None


def test_local_marker_tracking_rejects_ambiguity():
    cv2 = pytest.importorskip("cv2")
    import numpy as np

    image = np.full((120, 240, 3), 245, dtype="uint8")
    axis = (20, 60, 220, 60)
    cv2.circle(image, (80, 60), 8, (10, 10, 10), -1)
    assert position(image, axis, 16) == pytest.approx(30, abs=0.5)
    assert position(image, (220,60,20,60),16) == pytest.approx(70, abs=.5)
    cv2.circle(image, (160,60),8,(20,20,20),-1)
    assert position(image, axis,16) is None
