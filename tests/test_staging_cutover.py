from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace


def test_staging_cutover_rolls_back_without_overwriting_previous_profile(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    old = {"run": 11, "revision": "1" * 40}
    new = {"run": 12, "revision": "2" * 40}
    first = runtime.profile(old)
    first.mkdir(parents=True)
    (first / "state").write_text("previous")
    runtime.save({"live": old, "pending": None})
    events = []
    statuses = {11: {"active_game": False}}
    monkeypatch.setattr(runtime, "game_fence", nullcontext)
    monkeypatch.setattr(runtime, "health", lambda: statuses[11])
    monkeypatch.setattr(runtime, "stop", lambda candidate: events.append(("stop", candidate["run"])))
    monkeypatch.setattr(runtime, "remove", lambda candidate: events.append(("remove", candidate["run"])))
    monkeypatch.setattr(runtime, "launch", lambda candidate: events.append(("launch", candidate["run"])))
    monkeypatch.setattr(runtime, "start_previous", lambda candidate: events.append(("restore", candidate["run"])))
    monkeypatch.setattr(preview, "ensure_network", lambda: None)
    monkeypatch.setattr(preview, "own_profile", lambda path: None)
    monkeypatch.setattr(preview, "migrate_profile", lambda image, path: (path / "state").write_text("candidate"))
    monkeypatch.setattr(runtime, "wait", lambda candidate: candidate == old)
    runtime.feed = SimpleNamespace(check_current=lambda candidate: None)

    assert not runtime.switch(new, SimpleNamespace(pr=42, revision=new["revision"]))
    assert runtime.read()["live"] == old
    assert runtime.read()["pending"] is None
    assert (first / "state").read_text() == "previous"
    assert events == [("stop", 11), ("launch", 12), ("remove", 12), ("restore", 11)]


def test_staging_defers_switch_during_active_game(monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "deploy/pull-cd"))
    monkeypatch.syspath_prepend(str(root / "deploy/staging"))
    import preview

    runtime = preview.ContainerPreview(tmp_path, None, {})
    runtime.save({"live": {"run": 11, "revision": "1" * 40}, "pending": None})
    monkeypatch.setattr(runtime, "game_fence", nullcontext)
    monkeypatch.setattr(runtime, "health", lambda: {"active_game": True})
    monkeypatch.setattr(preview, "ensure_network", lambda: None)
    assert not runtime.switch({"run": 12, "revision": "2" * 40}, None)
    assert runtime.read()["pending"] is None
